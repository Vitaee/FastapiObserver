"""Request context must not leak between requests that run at the same time."""

from __future__ import annotations

import asyncio
import contextvars
import http.client
import json
import logging
import random
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest
import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, Request, Response
from fastapi.testclient import TestClient
from starlette.responses import StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fastapiobserver import (
    ObservabilitySettings,
    get_request_id,
    install_observability,
    set_user_context,
)
from fastapiobserver.logging import flush_logging
from fastapiobserver.middleware import RequestLoggingMiddleware
from fastapiobserver.request_context import (
    get_request_state,
    get_trace_id,
    get_user_context,
    set_trace_id,
)
from tests.helpers import capture_logs, free_port

_REQUESTS = 200


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/async/{n}")
    async def async_endpoint(n: int) -> dict[str, object]:
        set_user_context({"n": n})
        await asyncio.sleep(random.random() / 100)  # let other requests run in between
        return {"request_id": get_request_id(), "user": get_user_context()}

    @app.get("/sync/{n}")
    def sync_endpoint(n: int) -> dict[str, object]:
        set_user_context({"n": n})
        return {"request_id": get_request_id(), "user": get_user_context()}

    install_observability(app, ObservabilitySettings(), metrics_enabled=False)
    return app


def test_concurrent_requests_see_only_their_own_context() -> None:
    app = _app()

    async def main() -> list[tuple[int, str, httpx2.Response]]:
        transport = httpx2.ASGITransport(app=app)  # client 127.0.0.1: a trusted proxy
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:

            async def call(n: int) -> tuple[int, str, httpx2.Response]:
                request_id = f"req-{n}"
                kind = "async" if n % 2 else "sync"
                response = await client.get(f"/{kind}/{n}", headers={"x-request-id": request_id})
                return n, request_id, response

            return await asyncio.gather(*(call(n) for n in range(_REQUESTS)))

    results = asyncio.run(main())
    flush_logging()  # before pytest closes the captured stdout
    for n, request_id, response in results:
        assert response.json() == {"request_id": request_id, "user": {"n": n}}
        assert response.headers["x-request-id"] == request_id
    assert get_request_id() is None  # nothing left behind outside a request


def test_an_app_that_calls_itself_keeps_the_outer_requests_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OBS_LOG_LEVEL_ON_ERROR", "DEBUG")
    settings = ObservabilitySettings.from_env()
    log = logging.getLogger("tests.batch")
    app = FastAPI()

    @app.get("/item")
    async def item() -> None: ...

    @app.get("/batch")
    async def batch() -> None:
        set_user_context({"id": "u-1"})
        log.debug("before")
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.get("/item")
        log.debug("after")
        raise RuntimeError("boom")

    install_observability(app, settings, metrics_enabled=False)

    @app.middleware("http")  # so it runs before the inner request has a state of its own
    async def authenticate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path == "/item":
            set_user_context({"id": "service"})
        return await call_next(request)

    collector = capture_logs(settings)
    response = TestClient(app, raise_server_exceptions=False).get("/batch")
    flush_logging()

    lines = {line["message"]: line for line in collector.payloads if "request_id" in line}
    assert lines["request.completed"]["user_context"] == {"id": "service"}
    for message in ("before", "after", "request.failed"):
        assert lines[message]["request_id"] == response.headers["x-request-id"]
        assert lines[message]["user_context"] == {"id": "u-1"}


def test_an_app_inside_another_one_sees_the_user_that_was_set_outside() -> None:
    inner, outer = FastAPI(), FastAPI()

    @inner.get("/me")
    async def me() -> dict[str, object] | None:
        return get_user_context()

    async def identify(scope: Scope, receive: Receive, send: Send) -> None:
        set_user_context({"id": dict(scope["headers"])[b"host"].decode()})
        await inner(scope, receive, send)

    install_observability(inner, metrics_enabled=False)
    install_observability(outer, metrics_enabled=False)
    outer.mount("/inner", identify)

    for app, path in ((identify, "/me"), (outer, "/inner/me")):
        response = TestClient(app).get(path, headers={"host": "ada"})
        assert response.json() == {"id": "ada"}


def test_a_user_that_a_wrapper_sets_while_it_receives_the_body_is_kept() -> None:
    app = FastAPI()

    @app.post("/me")
    async def me(request: Request) -> dict[str, object]:
        await request.body()
        return {"user": get_user_context(), "has_request_id": get_request_id() is not None}

    async def identify(scope: Scope, receive: Receive, send: Send) -> None:
        async def identified_receive() -> Message:
            message = await receive()
            set_user_context({"id": message.get("body", b"").decode()})
            return message

        await app(scope, identified_receive if scope["type"] == "http" else receive, send)

    install_observability(app, metrics_enabled=False)
    response = TestClient(identify).post("/me", content=b"ada")
    assert response.json() == {"user": {"id": "ada"}, "has_request_id": True}


@pytest.mark.parametrize("by_hand", [False, True])
def test_a_server_goes_on_reading_outside_the_request_that_it_reads_for(by_hand: bool) -> None:
    """What Uvicorn starts from inside these calls, such as the connection's next request,
    gets a copy of their context."""
    app = FastAPI()
    in_server: list[tuple[str, contextvars.Context]] = []
    after: list[object] = []

    def current() -> tuple[object, ...]:
        return get_user_context(), get_request_id(), get_trace_id(), get_request_state()

    @app.post("/upload")
    async def upload(request: Request) -> StreamingResponse:
        set_user_context({"id": "alice"})
        set_trace_id("a" * 32)
        await request.body()
        after.append(get_user_context())
        return StreamingResponse(iter(["1", "2"]))

    if by_hand:
        app.add_middleware(RequestLoggingMiddleware, settings=ObservabilitySettings())
    else:
        install_observability(app, metrics_enabled=False)

    sent = asyncio.Event()

    async def receive() -> Message:
        in_server.append(("receive", contextvars.copy_context()))
        if len(in_server) == 1:
            return {"type": "http.request"}
        await sent.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        part = "start" if message["type"] == "http.response.start" else message.get("more_body")
        in_server.append((f"send {part}", contextvars.copy_context()))
        if part is False:
            sent.set()

    async def serve() -> None:
        await app({
            "type": "http", "method": "POST", "path": "/upload", "headers": [],
            "query_string": b"",
        }, receive, send)
        after.append(current())

    asyncio.run(serve())

    users = {call: context.run(get_user_context) for call, context in in_server}
    # Until the last part, a wrapper around the app still logs with the request's ID and user.
    alice = {"id": "alice"}
    assert users == {"receive": None, "send start": alice, "send True": alice, "send False": None}
    for call, context in in_server:
        if call in ("receive", "send False"):
            assert context.run(current) == (None, None, None, None)
    assert after == [alice, (None, None, None, None)]


def test_a_request_does_not_get_the_user_of_the_one_before_on_its_connection() -> None:
    app = FastAPI()
    log = logging.getLogger("tests.connection")

    @app.post("/upload")
    async def upload(request: Request, tasks: BackgroundTasks) -> int:
        async def later() -> None:
            await asyncio.sleep(0.2)
            log.info("later")

        set_user_context({"id": "alice"})
        set_trace_id("a" * 32)
        tasks.add_task(later)  # still runs while the next request is served
        return len(await request.body())

    @app.get("/me")
    async def me() -> dict[str, object]:
        return {"user": get_user_context(), "trace_id": get_trace_id()}

    async def identify(scope: Scope, receive: Receive, send: Send) -> None:
        name = dict(scope.get("headers", ())).get(b"x-name")
        if name:
            set_user_context({"id": name.decode()})
        await app(scope, receive, send)

    install_observability(app, metrics_enabled=False)
    collector = capture_logs()
    server = uvicorn.Server(uvicorn.Config(identify, port=free_port(), log_config=None))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.01)
        connection = http.client.HTTPConnection("127.0.0.1", server.config.port, timeout=10)

        def request(method: str, path: str, **options: Any) -> Any:
            connection.request(method, path, **options)
            return json.loads(connection.getresponse().read())

        size = 300_000  # Uvicorn stops reading at 64 KiB until the endpoint asks for more
        assert request("POST", "/upload", body=b"x" * size) == size
        assert request("GET", "/me", headers={"x-name": "bob"}) == {
            "user": {"id": "bob"}, "trace_id": None,
        }
        assert request("GET", "/me") == {"user": None, "trace_id": None}
        connection.close()
    finally:
        server.should_exit = True
        thread.join()
    assert flush_logging()

    lines = {line["message"]: line for line in collector.payloads}
    assert lines["later"]["user_context"] == {"id": "alice"}
    users = [
        line.get("user_context") for line in collector.payloads
        if line["message"] == "request.completed"
    ]
    assert sorted(users, key=str) == [None, {"id": "alice"}, {"id": "bob"}]


def test_the_user_an_outer_middleware_sets_stays_until_the_request_is_over() -> None:
    seen: list[object] = []
    app = _app()

    class Identify:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            set_user_context({"id": "u-1"})
            await self.app(scope, receive, send)
            seen.append(get_user_context())

    app.add_middleware(Identify)

    async def main() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            await client.get("/missing")
        seen.append(get_user_context())  # the next request in this task may have another user

    asyncio.run(main())
    flush_logging()

    assert seen == [{"id": "u-1"}, None]


async def _identify_async() -> None:
    set_user_context({"id": "u-1"})


def _identify_sync() -> None:  # in the thread pool, so in another context
    set_user_context({"id": "u-1"})


@pytest.mark.parametrize("identify", [_identify_async, _identify_sync])
def test_a_task_that_outlives_its_request_logs_its_request_id_and_user(identify) -> None:
    app = FastAPI()
    tasks: list[asyncio.Task[None]] = []

    async def finish_later(responded: asyncio.Event) -> None:
        await responded.wait()
        logging.getLogger("tests.later").info("finished late")

    @app.get("/start", dependencies=[Depends(identify)])
    async def start() -> None:
        tasks.append(asyncio.create_task(finish_later(responded)))

    install_observability(app, metrics_enabled=False)
    collector = capture_logs()
    responded = asyncio.Event()

    async def main() -> httpx2.Response:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/start")
        responded.set()
        await tasks[0]
        return response

    response = asyncio.run(main())
    flush_logging()

    messages = [payload["message"] for payload in collector.payloads]
    assert messages == ["request.completed", "finished late"]
    late = collector.payloads[1]
    assert late["request_id"] == response.headers["x-request-id"]
    assert late["user_context"] == {"id": "u-1"}
