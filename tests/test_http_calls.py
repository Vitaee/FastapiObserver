from __future__ import annotations

import asyncio
import gc
import importlib
import io
import logging
import weakref

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx2
import pytest

from fastapiobserver import (
    ObservabilitySettings,
    OTelSettings,
    install_observability,
    instrument_httpx_client,
    instrument_requests_session,
)
from fastapiobserver.propagation import (
    uninstrument_httpx_client,
    uninstrument_requests_session,
)
from fastapiobserver.request_context import RequestState, get_request_state, set_request_state


@pytest.fixture(autouse=True)
def restore_clients():
    yield
    uninstrument_httpx_client()
    uninstrument_requests_session()


def _call(app, caplog, *, traced=False, sampling_ratio=1.0):
    install_observability(
        app,
        ObservabilitySettings(),
        metrics_enabled=False,
        otel_settings=OTelSettings(enabled=traced, trace_sampling_ratio=sampling_ratio),
    )
    with caplog.at_level(logging.INFO, logger="fastapiobserver.middleware"):
        response = TestClient(app).get("/call")
    assert response.status_code == 200
    [record] = [r for r in caplog.records if r.message == "request.completed"]
    return record.event


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
def test_a_streamed_response_still_knows_how_long_it_took(library):
    http = pytest.importorskip(library)
    app = FastAPI()

    async def chunks():
        yield b"a"

    @app.get("/sync")
    def sync_call() -> float:
        transport = http.MockTransport(lambda _: http.Response(200, content=iter([b"a"])))
        with http.Client(transport=transport) as client:
            instrument_httpx_client(client)
            with client.stream("GET", "https://downstream.test/") as response:
                response.read()
        return response.elapsed.total_seconds()

    @app.get("/async")
    async def async_call() -> float:
        transport = http.MockTransport(lambda _: http.Response(200, content=chunks()))
        async with http.AsyncClient(transport=transport) as client:
            instrument_httpx_client(client)
            async with client.stream("GET", "https://downstream.test/") as response:
                await response.aread()
        return response.elapsed.total_seconds()

    install_observability(app, metrics_enabled=False)
    for path in ("/sync", "/async"):
        assert TestClient(app).get(path).json() > 0


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
@pytest.mark.parametrize("global_install", [False, True])
def test_httpx_sync_calls_count_once_without_tracing(library, global_install, caplog):
    http = pytest.importorskip(library)
    app = FastAPI()

    def respond(request):
        assert request.headers["x-request-id"]
        return http.Response(200, json={"ok": True})

    with http.Client(transport=http.MockTransport(respond)) as client:
        instrument_httpx_client(None if global_install else client)
        instrument_httpx_client(None if global_install else client)

        @app.get("/call")
        def call():
            for _ in range(3):
                assert client.get("https://downstream.test/items").status_code == 200
            return {}

        event = _call(app, caplog)
    assert event["http"]["count"] == 3
    assert event["http"]["ms"] >= 0
    assert "errors" not in event["http"]


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
@pytest.mark.parametrize(
    "error_name, category",
    [
        ("ConnectTimeout", "connect_timeout"),
        ("ReadTimeout", "read_timeout"),
        ("WriteTimeout", "write_timeout"),
        ("PoolTimeout", "pool_timeout"),
        ("ConnectError", "network_error"),
        ("RemoteProtocolError", "network_error"),
    ],
)
def test_failed_httpx_calls_are_counted_and_classified(library, error_name, category, caplog):
    http = pytest.importorskip(library)
    app = FastAPI()

    def fail(request):
        raise getattr(http, error_name)("https://user:secret@downstream.test/?token=secret")

    with http.Client(transport=http.MockTransport(fail)) as client:
        instrument_httpx_client(client)

        @app.get("/call")
        def call():
            with pytest.raises(getattr(http, error_name)):
                client.get("https://downstream.test/")
            return {}

        event = _call(app, caplog)
    assert event["http"]["count"] == 1
    assert event["http"]["errors"] == {category: 1}
    assert "secret" not in str(event)


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
def test_async_httpx_stream_errors_count_once(library, caplog):
    http = pytest.importorskip(library)
    app = FastAPI()

    class Stream(http.AsyncByteStream):
        async def __aiter__(self):
            yield b"first"
            raise http.ReadTimeout("body timed out")

    async def respond(request):
        return http.Response(200, stream=Stream())

    @app.get("/call")
    async def call():
        async with http.AsyncClient(transport=http.MockTransport(respond)) as client:
            instrument_httpx_client(client)
            with pytest.raises(http.ReadTimeout):
                async with client.stream("GET", "https://downstream.test/") as response:
                    assert "http" not in get_request_state().calls
                    async for _ in response.aiter_bytes():
                        pass
        return {}

    event = _call(app, caplog)
    assert event["http"]["count"] == 1
    assert event["http"]["errors"] == {"read_timeout": 1}


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
@pytest.mark.parametrize("sampling_ratio", [0.0, 1.0])
def test_async_calls_and_http_errors_count_with_tracing(
    library, caplog, span_exporter, sampling_ratio
):
    http = pytest.importorskip(library)
    app = FastAPI()

    async def respond(request):
        await asyncio.sleep(0)
        return http.Response(503 if request.url.path == "/fail" else 200, content=b"ok")

    @app.get("/call")
    async def call():
        async with http.AsyncClient(transport=http.MockTransport(respond)) as client:
            instrument_httpx_client(client)
            await asyncio.gather(
                *[client.get(f"https://downstream.test/{path}") for path in ("ok", "ok", "fail")]
            )
        return {}

    event = _call(app, caplog, traced=True, sampling_ratio=sampling_ratio)
    assert event["http"]["count"] == 3
    assert event["http"]["errors"] == {"http_5xx": 1}


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
@pytest.mark.parametrize("fail", [False, True])
def test_sync_streams_complete_or_fail_once(library, fail, caplog):
    http = pytest.importorskip(library)
    app = FastAPI()

    class Stream(http.SyncByteStream):
        def __iter__(self):
            yield b"first"
            if fail:
                raise http.ReadTimeout("stream timed out")
            yield b"last"

    with http.Client(
        transport=http.MockTransport(lambda _: http.Response(200, stream=Stream()))
    ) as client:
        instrument_httpx_client(client)

        @app.get("/call")
        def call():
            with client.stream("GET", "https://downstream.test/") as response:
                assert "http" not in get_request_state().calls
                if fail:
                    with pytest.raises(http.ReadTimeout):
                        response.read()
                else:
                    assert response.read() == b"firstlast"
                response.close()
            return {}

        event = _call(app, caplog)
    assert event["http"]["count"] == 1
    assert event["http"].get("errors", {}) == ({"read_timeout": 1} if fail else {})


def test_cancelled_async_call_propagates_and_is_counted(caplog):
    http = pytest.importorskip("httpx2")
    app = FastAPI()

    async def respond(request):
        raise asyncio.CancelledError()

    instrument_httpx_client()

    @app.get("/call")
    async def call():
        async with http.AsyncClient(transport=http.MockTransport(respond)) as client:
            instrument_httpx_client(client)  # global and per-client setup must not count twice
            with pytest.raises(asyncio.CancelledError):
                await client.get("https://downstream.test/")
        return {}

    event = _call(app, caplog)
    assert event["http"]["count"] == 1
    assert event["http"]["errors"] == {"cancelled": 1}


def test_manually_traced_call_counts_once(caplog, span_exporter):
    http = pytest.importorskip("httpx2")
    trace = pytest.importorskip("opentelemetry.trace")
    app = FastAPI()
    with http.Client(transport=http.MockTransport(lambda _: http.Response(200))) as client:
        instrument_httpx_client(client)

        @app.get("/call")
        def call():
            with trace.get_tracer("tests").start_as_current_span(
                "downstream", kind=trace.SpanKind.CLIENT, attributes={"http.method": "GET"}
            ):
                client.get("https://downstream.test/")
            return {}

        event = _call(app, caplog, traced=True)
    assert event["http"]["count"] == 1


@pytest.mark.parametrize("fail", [False, True])
def test_requests_streams_count_consumption_and_read_timeouts(fail, caplog):
    requests = pytest.importorskip("requests")
    urllib3 = pytest.importorskip("urllib3")
    app = FastAPI()

    class Body(io.BytesIO):
        def read(self, *args):
            if fail:
                raise urllib3.exceptions.ReadTimeoutError(None, "/", "read timed out")
            return super().read(*args)

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            response = requests.Response()
            response.request, response.status_code = request, 200
            response.raw = urllib3.response.HTTPResponse(Body(b"stream"), preload_content=False)
            return response

        def close(self):
            pass

    instrument_requests_session()
    with requests.Session() as session:
        session.mount("https://", Adapter())

        @app.get("/call")
        def call():
            with session.get("https://downstream.test/", stream=True) as response:
                assert "http" not in get_request_state().calls
                if fail:
                    with pytest.raises(requests.ConnectionError):
                        list(response.iter_content())
                else:
                    assert b"".join(response.iter_content()) == b"stream"
            return {}

        event = _call(app, caplog)
    assert event["http"]["count"] == 1
    assert event["http"].get("errors", {}) == ({"read_timeout": 1} if fail else {})


def test_a_requests_stream_is_freed_without_the_garbage_collector():
    requests = pytest.importorskip("requests")
    urllib3 = pytest.importorskip("urllib3")

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            response = requests.Response()
            response.request, response.status_code = request, 200
            response.raw = urllib3.response.HTTPResponse(
                io.BytesIO(b"a large file"), preload_content=False
            )
            return response

        def close(self):
            pass

    instrument_requests_session()
    set_request_state(RequestState(scope={}))
    gc.collect()
    gc.disable()
    try:
        with requests.Session() as session:
            session.mount("https://", Adapter())
            read, closed = [
                session.get("https://downstream.test/", stream=True) for _ in range(2)
            ]
        with pytest.raises(TypeError):
            read.iter_content("1024")  # at once, as without the library
        assert b"".join(read.iter_content(4)) == b"a large file"
        closed.close()
        freed = [weakref.ref(read), weakref.ref(closed)]
        del read, closed
        assert [response() for response in freed] == [None, None]
    finally:
        gc.enable()
        set_request_state(None)


def test_a_streamed_response_keeps_what_the_app_put_on_it():
    requests = pytest.importorskip("requests")
    urllib3 = pytest.importorskip("urllib3")

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            response = requests.Response()
            response.request, response.status_code = request, 200
            response.raw = urllib3.response.HTTPResponse(io.BytesIO(b"file"), preload_content=False)
            return response

        def close(self):
            pass

    instrument_requests_session()
    set_request_state(state := RequestState(scope={}))
    closed = []
    try:
        with requests.Session() as session:
            session.mount("https://", Adapter())
            with session.get("https://downstream.test/", stream=True) as response:
                close = response.close
                response.close = lambda: (closed.append(True), close())
                assert response.content == b"file"  # read to its end before it is closed
    finally:
        set_request_state(None)
    assert closed == [True]
    assert state.calls["http"][0] == 1


def test_calls_of_an_endpoint_that_was_called_with_the_same_client_are_counted(caplog):
    app = FastAPI()
    install_observability(app, ObservabilitySettings(), metrics_enabled=False)
    instrument_httpx_client()

    async def main() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://app") as client:

            @app.get("/outer")
            async def outer():
                await client.get("/inner")

            @app.get("/inner")
            async def inner():
                await client.get("/leaf")
                await client.get("/leaf")

            @app.get("/leaf")
            async def leaf():
                pass

            await client.get("/outer")

    with caplog.at_level(logging.INFO, logger="fastapiobserver.middleware"):
        asyncio.run(main())

    calls = {
        record.event["path"]: record.event.get("http", {}).get("count")
        for record in caplog.records
        if record.message == "request.completed"
    }
    assert calls == {"/leaf": None, "/inner": 2, "/outer": 1}


@pytest.mark.parametrize("traced", [False, True])
def test_requests_redirects_and_failures_count_once(traced, caplog, span_exporter):
    requests = pytest.importorskip("requests")
    app = FastAPI()

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            if request.url.endswith("/timeout"):
                raise requests.ReadTimeout("read timed out")
            response = requests.Response()
            response.request = request
            response.url = request.url
            response.status_code = 302 if request.url.endswith("/redirect") else 404
            response._content = b"not found"
            response._content_consumed = True
            if response.status_code == 302:
                response.headers["Location"] = "/missing"
            return response

        def close(self):
            pass

    instrument_requests_session()
    instrument_requests_session()
    with requests.Session() as session:
        session.mount("https://", Adapter())

        @app.get("/call")
        def call():
            assert session.get("https://downstream.test/redirect").status_code == 404
            with pytest.raises(requests.ReadTimeout):
                session.get("https://downstream.test/timeout")
            return {}

        event = _call(app, caplog, traced=traced)
    assert event["http"]["count"] == 2
    assert event["http"]["errors"] == {"http_4xx": 1, "read_timeout": 1}


def test_http_counting_does_not_require_opentelemetry_instrumentation(monkeypatch, caplog):
    http = pytest.importorskip("httpx2")
    original_import = importlib.import_module

    def import_module(name, *args, **kwargs):
        if name.startswith("opentelemetry.instrumentation"):
            raise ImportError("optional instrumentation not installed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", import_module)
    app = FastAPI()
    with http.Client(transport=http.MockTransport(lambda _: http.Response(200))) as client:
        instrument_httpx_client(client)

        @app.get("/call")
        def call():
            client.get("https://downstream.test/")
            return {}

        event = _call(app, caplog)
    assert event["http"]["count"] == 1


@pytest.mark.parametrize("library", ["httpx", "httpx2"])
def test_repeated_http_calls_emit_n_plus_one_warning_and_metric(library, caplog):
    http = pytest.importorskip(library)
    prometheus_client = pytest.importorskip("prometheus_client")
    app = FastAPI()

    def respond(request):
        return http.Response(200, json={"ok": True})

    with http.Client(transport=http.MockTransport(respond)) as client:
        instrument_httpx_client(client)

        @app.get("/orders")
        def list_orders():
            for item_id in range(12):
                client.get(
                    f"https://user:secret@downstream.test"
                    f"/hooks/secret-in-path/users/{item_id}?token=secret"
                )
            return {}

        install_observability(app, ObservabilitySettings(), metrics_enabled=True)

        def counted() -> float:
            return (
                prometheus_client.REGISTRY.get_sample_value(
                    "fastapiobserver_http_n_plus_one_total", {"route": "/orders"}
                )
                or 0.0
            )

        before = counted()
        with caplog.at_level(logging.WARNING, logger="fastapiobserver.middleware"):
            test_client = TestClient(app)
            assert test_client.get("/orders").status_code == 200
            assert test_client.get("/orders").status_code == 200

    warnings = [r.event for r in caplog.records if r.message == "http.n_plus_one"]
    assert len(warnings) == 1
    warning = warnings[0]
    assert warning["method"] == "GET"
    assert warning["route"] == "/orders"
    assert warning["count"] == 12
    # Method and host only: a path can hold a secret, as webhook URLs do.
    assert warning["target"] == "GET downstream.test"
    assert len(warning["target_fingerprint"]) == 64
    assert warning["code.function.name"].endswith("list_orders")
    assert "secret" not in str(warning)
    assert counted() - before == 2


def test_missing_or_unlimited_timeouts_warn_once_per_library_and_host(caplog):
    httpx = pytest.importorskip("httpx")
    requests = pytest.importorskip("requests")

    with caplog.at_level(logging.WARNING, logger="fastapiobserver.http_calls"):
        with httpx.Client(
            base_url="https://unlimited.test",
            timeout=None,
            transport=httpx.MockTransport(lambda _: httpx.Response(200)),
        ) as client:
            instrument_httpx_client(client)
            client.get("/first")
            client.get("/second")

        with httpx.Client(
            base_url="https://bounded.test",
            timeout=5.0,
            transport=httpx.MockTransport(lambda _: httpx.Response(200)),
        ) as bounded_client:
            instrument_httpx_client(bounded_client)
            bounded_client.get("/ok")

    httpx_warnings = [
        r.event for r in caplog.records if r.message == "http.timeout_missing"
    ]
    assert httpx_warnings == [
        {
            "library": "httpx",
            "host": "unlimited.test",
            "unlimited": ["connect", "read", "write", "pool"],
        }
    ]

    caplog.clear()

    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **kwargs):
            response = requests.Response()
            response.request, response.status_code = request, 200
            response._content, response._content_consumed = b"ok", True
            return response

        def close(self):
            pass

    instrument_requests_session()
    with requests.Session() as session:
        session.mount("https://", Adapter())
        with caplog.at_level(logging.WARNING, logger="fastapiobserver.http_calls"):
            session.get("https://bounded-req.test/items", timeout=3.0)
            session.get("https://partial-req.test/items", timeout=(2.0, None))
            session.get("https://no-timeout.test/items")
            session.get("https://no-timeout.test/other")

    req_warnings = [
        r.event for r in caplog.records if r.message == "http.timeout_missing"
    ]
    assert req_warnings == [
        {
            "library": "requests",
            "host": "partial-req.test",
            "unlimited": ["read"],
        },
        {
            "library": "requests",
            "host": "no-timeout.test",
            "unlimited": ["connect", "read"],
        },
    ]
