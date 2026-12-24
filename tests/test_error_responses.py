"""Unhandled exceptions are answered outside RequestLoggingMiddleware, and so is what a
middleware added later answers by itself. The request ID, log line and metrics must match
that answer all the same."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient
from starlette.types import ASGIApp, Receive, Scope, Send

from fastapiobserver import OTelSettings, install_observability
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
