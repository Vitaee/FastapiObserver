"""Unhandled exceptions are answered outside RequestLoggingMiddleware, and so is what a
middleware added later answers by itself. The request ID, log line and metrics must match
that answer all the same."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.testclient import TestClient
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fastapiobserver import (
    OTelSettings,
    SecurityPolicy,
    get_request_id,
    install_observability,
)
from fastapiobserver.logging import shutdown_logging
from fastapiobserver.plugins import register_metric_hook
from tests.helpers import capture_logs


def _failing_app() -> FastAPI:
    app = FastAPI()

    @app.get("/fail")
    def fail() -> None:
        raise RuntimeError("boom")

    return app


def _request_failure(app: FastAPI) -> tuple[Any, list[dict[str, Any]]]:
    """The app's response to a request that fails, and the lines it logged."""
    collector = capture_logs()
    response = TestClient(app, raise_server_exceptions=False).get("/fail")
    shutdown_logging()
    return response, collector.payloads


def _request_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [line for line in lines if line["message"].startswith("request.")]


def _answer_by_default(_: FastAPI) -> None:
    pass


def _answer_in_debug_mode(app: FastAPI) -> None:
    app.debug = True


def _answer_in_exception_handler(app: FastAPI) -> None:
    async def handle(_: Request, error: Exception) -> JSONResponse:
        logging.getLogger("app").warning("handled.in_app")
        return JSONResponse({"error": type(error).__name__}, status_code=503)

    app.add_exception_handler(Exception, handle)


def _answer_in_outer_middleware(app: FastAPI) -> None:
    async def catch(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        try:
            return await call_next(request)
        except RuntimeError:
            return JSONResponse({"error": "caught"}, status_code=502)

    app.middleware("http")(catch)  # the last one added is the outermost


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (_answer_by_default, 500),
        (_answer_in_debug_mode, 500),
        (_answer_in_exception_handler, 503),
        (_answer_in_outer_middleware, 502),
    ],
)
def test_the_log_line_and_metrics_describe_the_response_the_client_got(
    answer: Callable[[FastAPI], None], status: int
) -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = _failing_app()
    install_observability(app, metrics_enabled=False)
    answer(app)

    response, lines = _request_failure(app)

    assert response.status_code == status
    assert observed == [status]
    [line] = _request_lines(lines)
    assert line["message"] == "request.failed"
    assert line["request_id"] == response.headers["x-request-id"]
    assert line["event"]["status_code"] == status
    assert line["event"]["response_completed"] is True
    assert line["event"]["response_bytes"] == len(response.content)
    # The stack trace, and so the fingerprint, still starts at the middleware.
    assert line["error"]["type"] == "RuntimeError"
    assert line["error"]["stacktrace"].count("request_logging.py") == 1
    assert "starlette/middleware/errors.py" not in line["error"]["stacktrace"]


def test_what_a_middleware_added_later_answers_by_itself_is_logged_and_counted() -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()
    install_observability(app, metrics_enabled=False)

    async def authenticate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path == "/broken":
            raise RuntimeError("the token service is down")
        return JSONResponse({"error": "no token"}, status_code=401)

    app.middleware("http")(authenticate)
    app.add_middleware(CORSMiddleware, allow_origins=["*"])
    collector = capture_logs()
    client = TestClient(app, raise_server_exceptions=False)
    preflight = {"origin": "https://a.example", "access-control-request-method": "GET"}

    responses = [
        client.options("/orders", headers=preflight),
        client.get("/orders"),
        client.get("/broken"),
    ]
    shutdown_logging()

    lines = _request_lines(collector.payloads)
    assert [line["message"] for line in lines] == [
        "request.completed", "request.client_error", "request.failed",
    ]
    assert [line["event"]["status_code"] for line in lines] == observed == [200, 401, 500]
    assert [line["request_id"] for line in lines] == [
        response.headers["x-request-id"] for response in responses
    ]
    assert lines[-1]["error"]["message"] == "the token service is down"


class _CancelAfter:
    """A timeout middleware that cancels the app."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await asyncio.wait_for(self.app(scope, receive, send), 0.02)
        except asyncio.TimeoutError:
            await Response(status_code=504)(scope, receive, send)


def _stop_waiting(app: FastAPI) -> None:
    """A timeout middleware that leaves the endpoint running."""

    async def answer_in_time(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        try:
            return await asyncio.wait_for(call_next(request), 0.02)
        except asyncio.TimeoutError:
            return Response(status_code=504)

    app.middleware("http")(answer_in_time)


@pytest.mark.parametrize(
    "add_timeout", [lambda app: app.add_middleware(_CancelAfter), _stop_waiting]
)
def test_a_timeout_is_logged_with_the_status_the_client_got(
    add_timeout: Callable[[FastAPI], None],
) -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()

    @app.get("/fail")
    async def slow() -> None:
        await asyncio.sleep(0.1)

    install_observability(app, metrics_enabled=False)
    add_timeout(app)

    response, lines = _request_failure(app)

    assert response.status_code == 504
    assert observed == [504]
    [line] = _request_lines(lines)
    assert (line["message"], line["event"]["status_code"]) == ("request.server_error", 504)
    assert line["request_id"] == response.headers["x-request-id"]


class _Abandon:
    """A timeout middleware that doesn't wait for the app to end."""

    def __init__(self, app: ASGIApp, cancel: bool = False, answer: bool = True) -> None:
        self.app, self.cancel, self.answer = app, cancel, answer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        task = scope["state"]["task"] = asyncio.create_task(self.app(scope, receive, send))
        await asyncio.wait({task}, timeout=0.02)
        if self.cancel:
            task.cancel()
        if self.answer:
            await Response(status_code=504)(scope, receive, send)


async def _call_slow(app: FastAPI) -> list[Message]:
    """What *app* sends for ``/slow``, also after it returned."""
    scope: Scope = {
        "type": "http", "method": "GET", "path": "/slow", "headers": [], "query_string": b"",
        "state": {},
    }
    sent = await _call(app, scope)
    if "task" in scope["state"]:
        # Retrieve the late exception here so asyncio can't log it during another test.
        await asyncio.gather(scope["state"]["task"], return_exceptions=True)
    return sent


@pytest.mark.parametrize(
    ("add_timeout", "message"),
    [
        (lambda app: app.add_middleware(_Abandon, cancel=True), "request.server_error"),
        (lambda app: app.add_middleware(_Abandon), "request.failed"),
        (_stop_waiting, "request.failed"),
    ],
)
def test_a_request_that_ends_after_its_timeout_was_answered_is_logged_and_counted(
    add_timeout: Callable[[FastAPI], None], message: str
) -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()

    @app.get("/slow")
    async def slow() -> None:
        await asyncio.sleep(0.1)
        raise RuntimeError("too late")

    install_observability(app, metrics_enabled=False)
    add_timeout(app)
    collector = capture_logs()

    [start, *_] = asyncio.run(_call_slow(app))
    shutdown_logging()

    assert start["status"] == 504
    assert observed == [504]
    [line] = _request_lines(collector.payloads)
    assert line["event"]["response_completed"] is True
    assert (line["message"], line["event"]["status_code"]) == (message, 504)
    assert dict(start["headers"])[b"x-request-id"].decode() == line["request_id"]


async def _answer_late(scope: Scope, receive: Receive, send: Send) -> None:
    await asyncio.sleep(0.1)
    await Response("late")(scope, receive, send)


async def _return_once_the_client_left(scope: Scope, receive: Receive, send: Send) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def _fail_late(scope: Scope, receive: Receive, send: Send) -> None:
    await asyncio.sleep(0.1)
    raise RuntimeError("too late")


@pytest.mark.parametrize(
    ("endpoint", "answer", "expected"),
    [
        (_answer_late, True, ("request.failed", 504)),
        (_return_once_the_client_left, True, ("request.server_error", 504)),
        (_fail_late, False, ("request.failed", 500)),
        (_answer_late, False, ("request.completed", 200)),
    ],
)
def test_an_app_that_goes_on_after_its_timeout_is_logged_once(
    endpoint: ASGIApp, answer: bool, expected: tuple[str, int]
) -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()
    app.mount("/", endpoint)
    install_observability(app, metrics_enabled=False)
    app.add_middleware(_Abandon, answer=answer)
    collector = capture_logs()

    asyncio.run(_call_slow(app))
    shutdown_logging()

    [line] = _request_lines(collector.payloads)
    assert (line["message"], line["event"]["status_code"]) == expected
    assert observed == [line["event"]["status_code"]]


async def _call(app: FastAPI, scope: Scope, send: Send | None = None) -> list[Message]:
    """What *app* sends for *scope*, up to where it raises."""
    sent: list[Message] = []
    received, answered = False, asyncio.Event()

    async def receive() -> Message:
        nonlocal received
        if received:
            await answered.wait()  # a server then says that the request is over
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request"}

    async def record(message: Message) -> None:
        if answered.is_set():  # as Uvicorn does
            raise RuntimeError("the response is complete")
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            answered.set()

    with contextlib.suppress(Exception):
        await app(scope, receive, send or record)
    return sent


def test_a_response_that_the_server_could_not_send_is_not_logged_as_sent() -> None:
    app = _failing_app()
    app.mount("/", Response("done"))
    install_observability(app, metrics_enabled=False)
    collector = capture_logs()

    async def client_left(message: Message) -> None:
        raise OSError("the client left")

    asyncio.run(_call(app, {
        "type": "http", "method": "GET", "path": "/slow", "headers": [], "query_string": b"",
    }, client_left))
    shutdown_logging()

    [line] = _request_lines(collector.payloads)
    assert (line["message"], line["event"]["status_code"]) == ("request.failed", 500)
    assert line["event"]["response_completed"] is False


def test_a_second_response_that_the_server_refuses_does_not_replace_the_first() -> None:
    class AnswerThenCancel(_Abandon):
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                scope["state"]["task"].cancel()
                await asyncio.wait({scope["state"]["task"]})

    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()

    async def stream(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"a row", "more_body": True})
        await asyncio.sleep(10)

    app.mount("/", stream)
    install_observability(app, metrics_enabled=False)
    app.add_middleware(AnswerThenCancel)
    collector = capture_logs()
    sent: list[Message] = []

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start" and sent:
            raise RuntimeError("a response has started already")
        sent.append(message)

    asyncio.run(_call(app, {
        "type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"",
        "state": {},
    }, send))
    shutdown_logging()

    [line] = _request_lines(collector.payloads)
    assert (line["message"], line["event"]["status_code"]) == ("request.cancelled", 200)
    assert line["event"]["response_bytes"] == len(b"a row")
    assert observed == [200]


def test_an_attempt_that_ends_after_its_retry_began_is_logged_as_cancelled() -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()
    attempts: list[str | None] = []

    @app.get("/flaky")
    async def flaky() -> dict[str, int]:
        attempts.append(get_request_id())
        if len(attempts) == 1:
            try:
                await asyncio.sleep(10)
            finally:
                await asyncio.sleep(0.02)  # cleans up while the retry is under way
        await asyncio.sleep(0.05)
        return {"attempt": len(attempts)}

    install_observability(app, metrics_enabled=False)

    class Hedge:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            first = asyncio.create_task(self.app(scope, receive, send))
            await asyncio.sleep(0.02)
            first.cancel()
            await self.app(scope, receive, send)

    app.add_middleware(Hedge)
    collector = capture_logs()

    [start, _] = asyncio.run(_call(app, {
        "type": "http", "method": "GET", "path": "/flaky", "headers": [], "query_string": b"",
    }))
    shutdown_logging()

    cancelled, completed = _request_lines(collector.payloads)
    assert (cancelled["message"], cancelled["event"]["status_code"]) == ("request.cancelled", 499)
    assert (completed["message"], completed["event"]["status_code"]) == ("request.completed", 200)
    assert observed == [499, 200]
    assert [cancelled["request_id"], completed["request_id"]] == attempts
    assert dict(start["headers"])[b"x-request-id"].decode() == attempts[1]


@pytest.mark.parametrize("winner", [0, 1])
def test_only_the_attempt_that_answered_gets_the_clients_status(winner: int) -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()
    attempts: list[str | None] = []

    @app.get("/")
    async def answer() -> None:
        attempts.append(get_request_id())
        await asyncio.sleep(0.05 if len(attempts) - 1 == winner else 10)

    install_observability(app, metrics_enabled=False)

    class Race:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            tasks = [asyncio.create_task(self.app(scope, receive, send)) for _ in range(2)]
            _, late = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in late:
                task.cancel()
            await asyncio.wait(late)

    app.add_middleware(Race)
    collector = capture_logs()

    [start, _] = asyncio.run(_call(app, {
        "type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"",
    }))
    shutdown_logging()

    completed, cancelled = _request_lines(collector.payloads)
    assert (completed["message"], completed["event"]["status_code"]) == ("request.completed", 200)
    assert (cancelled["message"], cancelled["event"]["status_code"]) == ("request.cancelled", 499)
    assert cancelled["event"]["response_completed"] is False
    assert observed == [200, 499]
    assert completed["request_id"] == attempts[winner]
    assert dict(start["headers"])[b"x-request-id"].decode() == attempts[winner]


def test_attempts_that_both_answer_are_each_logged_with_their_own_status() -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()
    attempts: list[int] = []

    @app.get("/")
    async def answer() -> Response:
        attempts.append(attempt := len(attempts))
        await asyncio.sleep(attempt * 0.03)

        async def rows() -> AsyncIterator[bytes]:
            yield b"1"
            if attempt:
                raise RuntimeError("nobody reads this one any more")

        return StreamingResponse(rows(), status_code=200 + attempt)

    install_observability(app, metrics_enabled=False)

    class FirstAnswer:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            async def drop(_: Message) -> None: ...
            await asyncio.gather(
                self.app(scope, receive, send), self.app(scope, receive, drop),
                return_exceptions=True,
            )

    app.add_middleware(FirstAnswer)
    collector = capture_logs()

    asyncio.run(_call(app, {
        "type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b"",
    }))
    shutdown_logging()

    lines = _request_lines(collector.payloads)
    assert [line["event"]["status_code"] for line in lines] == observed == [200, 201]


class _Buffer:
    """A middleware that sends nothing before the response is complete."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        messages: list[Message] = []

        async def keep(message: Message) -> None:
            messages.append(message)

        await self.app(scope, receive, keep)
        for message in messages:
            await send(message)


async def _pass_on(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    return await call_next(request)


def test_an_empty_stream_is_not_logged_as_a_client_that_left() -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()

    @app.get("/export")
    async def export() -> StreamingResponse:
        async def rows() -> AsyncIterator[bytes]:
            for row in ():
                yield row

        return StreamingResponse(rows())

    install_observability(app, metrics_enabled=False)
    app.middleware("http")(_pass_on)
    collector = capture_logs()

    asyncio.run(_call(app, {
        "type": "http", "method": "GET", "path": "/export", "headers": [], "query_string": b"",
        "asgi": {"spec_version": "2.3"},  # Starlette then listens for a client that leaves
    }))
    shutdown_logging()

    [line] = _request_lines(collector.payloads)
    assert line["message"] == "request.completed"
    assert line["event"]["client_disconnected"] is False
    assert line["event"]["response_completed"] is True
    assert observed == [200]


@pytest.mark.parametrize(
    "add_middleware",
    [
        lambda app: None,
        lambda app: app.add_middleware(GZipMiddleware),  # keeps the start until there is a body
        lambda app: app.middleware("http")(_pass_on),
        lambda app: app.add_middleware(_Buffer),
    ],
)
@pytest.mark.parametrize("chunks", [[], [b"a row"]])
def test_a_stream_that_fails_is_logged_with_what_the_client_got(
    add_middleware: Callable[[FastAPI], None], chunks: list[bytes]
) -> None:
    observed: list[int] = []
    register_metric_hook("status", lambda _, response, __: observed.append(response.status_code))
    app = FastAPI()

    @app.get("/export")
    async def export() -> StreamingResponse:
        async def rows() -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk
            raise RuntimeError("the database is down")

        return StreamingResponse(rows(), media_type="text/plain")

    _answer_in_exception_handler(app)
    policy = SecurityPolicy(log_response_body=True)
    install_observability(app, metrics_enabled=False, security_policy=policy)
    add_middleware(app)
    collector = capture_logs()

    [start, *bodies] = asyncio.run(_call(app, {
        "type": "http", "method": "GET", "path": "/export", "query_string": b"",
        "headers": [(b"accept-encoding", b"gzip")],
    }))
    shutdown_logging()

    [line] = _request_lines(collector.payloads)
    assert line["message"] == "request.failed"
    assert [line["event"]["status_code"]] == observed == [start["status"]]
    assert dict(start["headers"])[b"x-request-id"].decode() == line["request_id"]
    if start["status"] != 200:  # and not what never left the app
        [body] = bodies
        assert line["event"]["response_completed"] is True
        assert line["event"]["response_bytes"] == len(body["body"])
        assert line["event"]["response_body"] == body["body"].decode()


@pytest.mark.parametrize("fail", [False, True])
def test_a_finished_request_is_freed_without_the_garbage_collector(
    fail: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pytest's handlers keep every record, and an exception in one leads to the request.
    monkeypatch.setattr(logging.getLogger("fastapiobserver.middleware"), "propagate", False)

    class Upload:
        pass

    uploads: list[weakref.ref[Upload]] = []
    timers: list[asyncio.TimerHandle] = []
    app = FastAPI()

    @app.get("/upload")
    async def upload(request: Request) -> None:
        request.state.upload = Upload()
        uploads.append(weakref.ref(request.state.upload))
        # A timer keeps the context it was started in, as the timeouts of clients do.
        timers.append(asyncio.get_running_loop().call_later(60, print))
        if fail:
            raise RuntimeError("boom")

    install_observability(app, metrics_enabled=False)

    async def main() -> bool:
        await _call(app, {
            "type": "http", "method": "GET", "path": "/upload", "headers": [],
            "query_string": b"",
        })
        return uploads[0]() is None

    gc.collect()
    gc.disable()
    try:
        assert asyncio.run(main())
    finally:
        gc.enable()


def test_the_apps_exception_handler_logs_with_the_request_id() -> None:
    app = _failing_app()
    install_observability(app, metrics_enabled=False)
    _answer_in_exception_handler(app)

    response, lines = _request_failure(app)

    [line] = [line for line in lines if line["message"] == "handled.in_app"]
    assert line["request_id"] == response.headers["x-request-id"]


def test_a_request_whose_exception_handler_fails_is_still_logged_once() -> None:
    def handle(_: Request, __: Exception) -> Response:
        raise ValueError("the handler failed too")

    app = _failing_app()
    install_observability(app, metrics_enabled=False)
    app.add_exception_handler(Exception, handle)

    response, lines = _request_failure(app)

    assert response.status_code == 500
    [line] = _request_lines(lines)
    assert line["error"]["type"] == "RuntimeError"
    assert line["event"]["status_code"] == 500
    assert line["event"]["response_completed"] is False


def test_context_variables_that_a_log_handler_sets_reach_the_server() -> None:
    """Sentry remembers the exception it reported in one, and skips it at the server."""
    reported: ContextVar[BaseException | None] = ContextVar("reported", default=None)

    class ErrorReporter(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.exc_info:
                reported.set(record.exc_info[1])

    app = _failing_app()
    install_observability(app, metrics_enabled=False)
    already_reported: list[bool] = []

    async def server(scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await app(scope, receive, send)
        except RuntimeError as error:
            already_reported.append(reported.get() is error)

    logger = logging.getLogger("fastapiobserver.middleware")
    reporter = ErrorReporter()
    logger.addHandler(reporter)
    try:
        TestClient(server).get("/fail")
    finally:
        logger.removeHandler(reporter)

    assert already_reported == [True]


def test_a_timeout_during_a_retry_is_logged_with_the_status_the_client_got() -> None:
    app = FastAPI()
    attempts: list[str | None] = []

    @app.get("/slow")
    async def slow() -> StreamingResponse:
        attempts.append(get_request_id())

        async def rows() -> AsyncIterator[bytes]:
            yield b"1"
            raise RuntimeError("boom")

        if len(attempts) == 2:
            await asyncio.sleep(10)
        return StreamingResponse(rows())

    class Retry:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            try:
                await self.app(scope, receive, send)
            except RuntimeError:
                await self.app(scope, receive, send)

    install_observability(app, metrics_enabled=False)
    app.add_middleware(_Buffer)  # it still has the first response when that one fails
    app.add_middleware(Retry)
    app.add_middleware(_Abandon, cancel=True)
    collector = capture_logs()

    [start, *_] = asyncio.run(_call_slow(app))
    shutdown_logging()

    failed, timed_out = _request_lines(collector.payloads)
    assert (failed["message"], failed["event"]["status_code"]) == ("request.failed", 500)
    assert timed_out["event"]["status_code"] == start["status"] == 504
    assert dict(start["headers"])[b"x-request-id"].decode() == attempts[1]


def test_a_retry_outside_the_middleware_is_logged_as_another_request() -> None:
    class Retry:
        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            try:
                await self.app(scope, receive, send)
            except RuntimeError:
                await self.app(scope, receive, send)

    app = FastAPI()
    attempts: list[int] = []

    @app.get("/fail")
    def fail_once() -> dict[str, bool]:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("boom")
        return {"ok": True}

    install_observability(app, metrics_enabled=False)
    app.add_middleware(Retry)

    response, lines = _request_failure(app)

    failed, completed = _request_lines(lines)
    assert (failed["message"], failed["event"]["status_code"]) == ("request.failed", 500)
    assert (completed["message"], completed["event"]["status_code"]) == ("request.completed", 200)
    assert response.headers["x-request-id"] == completed["request_id"] != failed["request_id"]


@pytest.mark.parametrize("instrumented_first", [True, False])
def test_opentelemetrys_instrumentation_still_traces_the_error_response(
    span_exporter: Any, instrumented_first: bool
) -> None:
    trace_api = pytest.importorskip("opentelemetry.trace")
    instrumentation = pytest.importorskip("opentelemetry.instrumentation.fastapi")
    # Sets up the provider that the instrumentation below uses.
    install_observability(
        FastAPI(), metrics_enabled=False, otel_settings=OTelSettings(enabled=True)
    )
    app = _failing_app()
    app.telemetry = {"tracing": False}  # type: ignore[assignment]  # FastAPI's own, from 0.142
    _answer_in_exception_handler(app)
    if instrumented_first:
        instrumentation.FastAPIInstrumentor.instrument_app(app)
    install_observability(app, metrics_enabled=False)
    if not instrumented_first:
        instrumentation.FastAPIInstrumentor.instrument_app(app)

    response, lines = _request_failure(app)

    assert response.status_code == 503
    trace_api.get_tracer_provider().force_flush()
    [span] = [s for s in span_exporter.get_finished_spans() if s.kind.name == "SERVER"]
    assert span.attributes["http.status_code"] == 503
    [line] = _request_lines(lines)
    assert line["trace_id"] == f"{span.context.trace_id:032x}"
    assert line["request_id"] == response.headers["x-request-id"]
