from __future__ import annotations

import asyncio
import logging
import time
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from functools import partial
from types import TracebackType
from typing import Any, Callable

from anyio import get_cancelled_exc_class
from starlette.applications import Starlette
from starlette.middleware.errors import ServerErrorMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketDisconnect

from ..config import ObservabilitySettings
from ..core.recording import CallKind
from ..library_metrics import report_metric
from ..logging.filters import RequestIdFilter, TraceContextFilter
from ..logging.held import LogSamplingFilter, keep_request_logs, will_write_request_log
from ..gc_pauses import GC_PAUSE_SECONDS, gc_seconds
from ..loop_watchdog import last_loop_block_window
from ..metrics import MetricsBackend, NoopMetricsBackend
from ..pools import check_pools
from ..plugins import _METRIC_HOOKS
from ..request_context import (
    _N_PLUS_ONE_MIN_REPEATS,
    UNMATCHED_ROUTE,
    RequestState,
    call_server,
    clear_request_context,
    enter_request_context,
    restore_request_context,
)
from ..security import (
    SecurityPolicy,
    TrustedProxyPolicy,
    is_body_capturable,
)
from ..utils import with_and_without_slash
from .body_capture import _BodyCapture
from .context import _RequestContextManager
from .events import (
    _RequestEventBuilder,
    _classify_error,
    _extract_route_template,
    _resolve_route_template,
)
from .headers import _get_header, _upsert_header
from .ip import _IpResolver
from .metrics import _MetricsRecorder

_MAX_REPORTED_STATEMENTS = 1024
# Metric labels take the method only from this set, as OpenTelemetry does, so a
# client can't add a time series per made-up method.
_HTTP_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "DELETE", "CONNECT", "OPTIONS", "TRACE", "PATCH"}
)
_CONTEXT_FILTERS = (RequestIdFilter(), TraceContextFilter(), LogSamplingFilter())
# Where ResponseObserver keeps the request's _Answer, in the ASGI scope.
_ANSWER_KEY = "fastapiobserver.answer"


def _ws_frame_bytes(message: Message) -> int:
    data = message.get("bytes")
    if isinstance(data, (bytes, bytearray)):
        return len(data)
    text = message.get("text")
    return len(text.encode("utf-8")) if isinstance(text, str) else 0


def _tag_pauses(
    request_state: RequestState, start: float, end: float, *, include_gc: bool = True
) -> None:
    """Tag a request that the event loop or the garbage collector stalled while it ran."""
    block_start, block_end = last_loop_block_window()
    if block_end > start and block_start < end:
        request_state.record_diagnostic_fact("event_loop.blocked")
    if include_gc:
        gc_pause = gc_seconds() - request_state.gc_seconds_at_start
        if gc_pause >= GC_PAUSE_SECONDS:
            request_state.record_gc_pause(gc_pause)


def _attach_state_fields(
    event: dict[str, Any], route_template: str, request_state: RequestState
) -> None:
    if route_template != UNMATCHED_ROUTE:
        event["http.route"] = route_template
    if request_state.after_disconnect_calls:
        event["after_disconnect_calls"] = dict(request_state.after_disconnect_calls)
    if not request_state.closed:
        request_state.check_held_connection()
        if request_state.validation_errors:
            event["validation_errors"] = list(request_state.validation_errors)
        if request_state.observed_diagnostics:
            event["diagnostics"] = sorted(request_state.observed_diagnostics)
        if request_state.gc_pause_seconds is not None:
            event["gc_pause_ms"] = round(request_state.gc_pause_seconds * 1000)
        event.update(request_state.summarize_calls())


@dataclass(slots=True, eq=False)
class _Answer:
    """What the client gets, as ``ResponseObserver`` sees it from outside all middleware."""

    start: float
    status_code: int | None = None  # None until the response starts
    finished_at: float | None = None  # when its last body left
    exchange: _Exchange | None = None  # None until the request reaches the middleware
    attempts: int = 0  # how often it got there: a middleware outside can try again
    attempt: int | None = None  # whose response it is. None if something outside answers itself
    # What ResponseObserver has to finish: the exchanges still without a response.
    unanswered: list[tuple[RequestLoggingMiddleware, _Exchange]] = field(default_factory=list)
    over: bool = False  # ResponseObserver is done. The endpoint can still run, after a timeout.


@dataclass(slots=True, eq=False)
class _Exchange:
    """An HTTP request and its response, as far as they went."""

    scope: Scope
    method: str
    path: str
    client_ip: str | None
    request_id: str
    state: RequestState
    request_body: _BodyCapture
    response_body: _BodyCapture
    start: float
    status_code: int = 500
    has_response: bool = False  # of the app, or of what is outside once it is unanswered
    has_trailers: bool = False
    response_started: float | None = None
    first_body: float | None = None
    response_finished: float | None = None
    app_finished: float | None = None  # None until the app returned, or if it failed
    response_bytes: int = 0
    disconnected_at: float | None = None
    cancelled: bool = False
    error: Exception | None = None
    traceback: TracebackType | None = None  # without the frames outside the middleware
    # What to log it in, for a request that ResponseObserver finishes.
    context: Context | None = None
    answer: _Answer | None = None
    attempt: int = 0

    @property
    def client_answer(self) -> _Answer | None:
        """What the client gets, unless that is the response of another attempt."""
        answer = self.answer
        return answer if answer is not None and answer.attempt in (None, self.attempt) else None

    @property
    def client_status(self) -> int | None:
        """The status the client already got, from the app or from a middleware outside."""
        answer = self.client_answer
        if answer is not None:
            return answer.status_code
        return self.status_code if self.has_response else None

    @property
    def finished_at(self) -> float | None:
        """When the client had the whole response. The app can be cancelled before it knows."""
        answer = self.client_answer
        if self.response_finished is None and answer is not None:
            return answer.finished_at
        return self.response_finished

    def forget_response(self) -> None:
        """The app's response never got to the client: a middleware outside, such as GZip,
        still had it when the app failed."""
        self.has_response = self.has_trailers = False
        self.response_started = self.first_body = None
        self.response_bytes = 0
        self.response_body.clear()
        if self.client_answer is not None:
            self.client_answer.attempt = None


@dataclass(slots=True, eq=False)
class _Session:
    """A WebSocket session, as far as it went."""

    scope: Scope
    client_ip: str | None
    state: RequestState
    start: float
    accepted: bool = False
    accepted_route: str = UNMATCHED_ROUTE  # labels what is counted while it is open
    close_code: int | None = None
    messages_received: int = 0
    messages_sent: int = 0
    bytes_received: int = 0
    bytes_sent: int = 0
    error: Exception | None = None


class RequestLoggingMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        settings: ObservabilitySettings,
        security_policy: SecurityPolicy | None = None,
        trusted_proxy_policy: TrustedProxyPolicy | None = None,
        metrics_backend: MetricsBackend | None = None,
        configure_logging: bool = True,
        observer: ResponseObserver | None = None,
    ) -> None:
        if observer is not None:
            observer.middleware = self
        self.app = app
        self.settings = settings
        self.configure_logging = configure_logging
        self.security_policy = security_policy or SecurityPolicy()
        self.trusted_proxy_policy = trusted_proxy_policy or TrustedProxyPolicy()
        self.metrics_backend = metrics_backend or NoopMetricsBackend()
        self.logger = logging.getLogger("fastapiobserver.middleware")
        # Capture context before application filters and queues see diagnostics.
        # Filters also work with factories that already define these fields.
        for context_filter in reversed(_CONTEXT_FILTERS):
            if context_filter not in self.logger.filters:
                self.logger.filters.insert(0, context_filter)
        self.ip_resolver = _IpResolver(self.trusted_proxy_policy)
        self.context_manager = _RequestContextManager(self.settings)
        self.event_builder = _RequestEventBuilder(self.security_policy)
        self.metrics_recorder = _MetricsRecorder(
            settings=self.settings,
            metrics_backend=self.metrics_backend,
            logger=self.logger,
        )
        self._log_exclude_paths = with_and_without_slash(settings.log_exclude_paths)
        self._reported_statements: dict[tuple[str, ...], None] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await self._handle_websocket(scope, receive, send)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        answer: _Answer | None = scope.get(_ANSWER_KEY)
        if answer is not None:
            # A middleware outside this one caught a failure and tries again.
            _finish_all(answer.unanswered)
        exchange = self._begin(scope)
        if answer is not None:
            exchange.answer = answer
            answer.exchange = exchange
            exchange.attempt = answer.attempts = answer.attempts + 1
        else:  # added by hand, so there is no ResponseObserver to do this
            receive, send = partial(call_server, receive), partial(_send_to_server, send)
        try:
            check_pools()
            await self.app(
                scope,
                partial(self._receive, exchange, receive),
                partial(self._send, exchange, send),
            )
        except Exception as exc:
            exchange.error = exc
            exchange.traceback = exc.__traceback__
            self._settle(exchange, 500)
            raise
        except get_cancelled_exc_class():
            # The client left, the server is shutting down or a timeout fired.
            # Not a server error: without a response, use nginx's 499.
            exchange.cancelled = True
            self._settle(exchange, 499)
            raise
        else:
            if exchange.response_finished is not None:
                exchange.app_finished = time.perf_counter()
                if will_write_request_log(logging.INFO, exchange.state):
                    await _let_response_leave()
        finally:
            check_pools()
            if exchange.context is None:
                self._finish(exchange)

    def _settle(self, exchange: _Exchange, status_code: int) -> None:
        """Give an exchange that failed or was cancelled the status that the client got, or
        *status_code* and let ``ResponseObserver`` finish it, once something outside answers."""
        if exchange.client_status is not None:
            exchange.status_code = exchange.client_status
        elif exchange.response_finished is None:
            exchange.forget_response()
            exchange.status_code = status_code
            answer = exchange.answer
            # What comes after a retry began, or after the observer is done, isn't its answer.
            if answer is not None and answer.exchange is exchange:
                exchange.context = copy_context()
                answer.unanswered.append((self, exchange))

    def _begin(self, scope: Scope, start: float | None = None) -> _Exchange:
        start = time.perf_counter() if start is None else start
        policy = self.security_policy
        raw_headers = scope.get("headers", [])
        client_ip, trusted_source = self.ip_resolver.resolve(scope, raw_headers)
        request_id, state = self.context_manager.initialize(scope, raw_headers, trusted_source)
        state.observer_logging = self.configure_logging
        return _Exchange(
            scope=scope,
            method=scope.get("method", "UNKNOWN"),
            path=scope.get("path", ""),
            client_ip=client_ip,
            request_id=request_id,
            state=state,
            request_body=_BodyCapture(
                enabled=policy.log_request_body
                and is_body_capturable(_get_header(raw_headers, b"content-type"), policy),
                max_length=policy.max_body_length,
            ),
            response_body=_BodyCapture(
                enabled=policy.log_response_body, max_length=policy.max_body_length
            ),
            start=start,
        )

    async def _receive(self, exchange: _Exchange, receive: Receive) -> Message:
        message = await receive()
        if (message["type"] == "http.disconnect" and exchange.disconnected_at is None
                and exchange.finished_at is None):  # servers say it after a whole response too
            exchange.disconnected_at = time.perf_counter()
            exchange.state.disconnected = True
        exchange.request_body.capture_from_message(message, "http.request")
        return message

    async def _send(self, exchange: _Exchange, send: Send, message: Message) -> None:
        message_type = message["type"]
        if message_type == "http.response.start":
            answered = exchange.client_status
            # What the client already got counts, such as the 504 of a timeout middleware.
            exchange.status_code = int(message.get("status", 500)) if answered is None else answered
            exchange.has_response = True
            if exchange.answer is not None and exchange.answer.status_code is None:
                exchange.answer.attempt = exchange.attempt
            exchange.has_trailers = bool(message.get("trailers", False))
            headers = message.get("headers", [])
            if self.security_policy.log_response_body:
                content_type = _get_header(headers, b"content-type")
                exchange.response_body.set_enabled(
                    is_body_capturable(content_type, self.security_policy)
                )
            await send(self._with_request_id(message, exchange))
            exchange.response_started = time.perf_counter()
            return

        is_body = message_type == "http.response.body"
        # A server such as Granian can send a file by itself, given its path.
        last_body = _is_last_body(message)
        exchange.response_body.capture_from_message(message, "http.response.body")
        if last_body and exchange.state.span is not None:
            # ASGI tracing may end its server span inside send(final_body).
            self._report_repeated_statement(exchange.method, "", exchange.state, warn=False)
        await send(message)

        body = message.get("body", b"") if is_body else b""
        exchange.response_bytes += len(body)
        first_chunk = exchange.first_body is None and bool(body)
        finished = exchange.response_finished is None and (
            (last_body and not exchange.has_trailers)
            or (
                message_type == "http.response.trailers"
                and not message.get("more_trailers", False)
            )
        )
        if first_chunk or finished:
            sent_at = time.perf_counter()
            if first_chunk:
                exchange.first_body = sent_at
            if finished:
                exchange.response_finished = sent_at
                self._observe_response(exchange, sent_at - exchange.start)

    def _with_request_id(self, response_start: Message, exchange: _Exchange) -> Message:
        headers = _upsert_header(
            response_start.get("headers", []),
            self.settings.response_request_id_header,
            exchange.request_id,
        )
        return {**response_start, "headers": headers}

    def _finish(self, exchange: _Exchange) -> None:
        try:
            if exchange.context is None:
                self._finalize_request(exchange)
            else:
                _run_in(exchange.context, self._finalize_request, exchange)
        finally:
            exchange.state.close()
            if exchange.answer is None:  # no ResponseObserver restores the context
                clear_request_context()
            # The traceback leads back here. Without this, a failed request stays in memory
            # until the garbage collector finds the cycle.
            exchange.error = exchange.traceback = exchange.context = None

    def _finalize_request(self, exchange: _Exchange) -> None:
        app_finished = exchange.app_finished or time.perf_counter()
        start, state = exchange.start, exchange.state
        disconnected_at, finished_at = exchange.disconnected_at, exchange.finished_at
        if exchange.response_started is None and exchange.error is None:
            if exchange.client_status is not None:
                exchange.status_code = exchange.client_status
            elif disconnected_at is not None:
                exchange.status_code = 499
        _tag_pauses(state, start, app_finished)
        app_duration_seconds = max(0.0, app_finished - start)
        duration_seconds = max(
            0.0, (finished_at if finished_at is not None else app_finished) - start
        )
        if exchange.error is not None:
            level, message = logging.ERROR, "request.failed"
        elif exchange.cancelled and exchange.status_code < 500:
            level, message = logging.WARNING, "request.cancelled"
        elif disconnected_at is not None:
            level, message = logging.WARNING, "request.client_disconnected"
        elif exchange.status_code >= 500:
            level, message = logging.ERROR, "request.server_error"
        elif exchange.status_code >= 400:
            level, message = logging.WARNING, "request.client_error"
        else:
            level, message = logging.INFO, "request.completed"

        route_template = _extract_route_template(exchange.scope, state)
        failed = level >= logging.ERROR
        slow = app_duration_seconds * 1000 >= self.settings.log_slow_request_ms
        if failed or slow:
            keep_request_logs(failed=failed)
        excluded = level < logging.WARNING and not slow and (
            exchange.path in self._log_exclude_paths or route_template in self._log_exclude_paths
        )
        # Building and redacting the event is the costliest step; skip it when
        # the record would be dropped by the log level or sampling policy anyway.
        if not excluded and self.logger.isEnabledFor(level) and (
            self.logger.handlers or will_write_request_log(level, state)
        ):
            safe_event = self.event_builder.build(
                method=exchange.method,
                path=exchange.path,
                status_code=exchange.status_code,
                duration_seconds=duration_seconds,
                client_ip=exchange.client_ip,
                request_body=exchange.request_body.value,
                response_body=exchange.response_body.value,
                error_type=_classify_error(exchange.status_code, exchange.error),
                exception=exchange.error,
            )
            safe_event["app_duration_ms"] = round(app_duration_seconds * 1000, 3)
            safe_event["response_start_ms"] = (
                round(max(0.0, exchange.response_started - start) * 1000, 3)
                if exchange.response_started is not None else None
            )
            if exchange.first_body is None:
                safe_event["first_body_ms"] = safe_event["stream_duration_ms"] = None
            elif exchange.first_body == finished_at:
                # A single successful body send already has its elapsed time.
                safe_event["first_body_ms"] = safe_event["duration_ms"]
                safe_event["stream_duration_ms"] = 0.0
            else:
                safe_event["first_body_ms"] = round(
                    max(0.0, exchange.first_body - start) * 1000, 3
                )
                safe_event["stream_duration_ms"] = (
                    round(max(0.0, finished_at - exchange.first_body) * 1000, 3)
                    if finished_at is not None else None
                )
            safe_event["response_bytes"] = exchange.response_bytes
            safe_event["response_completed"] = finished_at is not None
            safe_event["cancelled"] = exchange.cancelled
            safe_event["client_disconnected"] = disconnected_at is not None
            if disconnected_at is not None:
                safe_event["after_disconnect_ms"] = round(
                    max(0.0, app_finished - disconnected_at) * 1000, 3
                )
            _attach_state_fields(safe_event, route_template, state)
            self.logger.log(
                level,
                message,
                exc_info=(type(exchange.error), exchange.error, exchange.traceback)
                if exchange.error is not None else None,
                extra={"event": safe_event},
            )

        metric_method = exchange.method if exchange.method in _HTTP_METHODS else "_OTHER"
        self._emit_request_diagnostics(metric_method, route_template, state)

        if exchange.response_finished is None:  # else it's counted already
            self._observe_response(exchange, duration_seconds)

    async def _handle_websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        start = time.perf_counter()
        raw_headers = scope.get("headers", [])
        client_ip, trusted_source = self.ip_resolver.resolve(scope, raw_headers)
        _request_id, state = self.context_manager.initialize(scope, raw_headers, trusted_source)
        state.observer_logging = self.configure_logging
        # OBS_LOG_SAMPLE_RATE is for requests. A session can stay open for hours,
        # and holding its lines until it closes would then drop them.
        state.sampled = True
        session = _Session(scope=scope, client_ip=client_ip, state=state, start=start)
        try:
            check_pools()
            await self.app(
                scope,
                partial(self._receive_message, session, receive),
                partial(self._send_message, session, send),
            )
        except WebSocketDisconnect as exc:
            # The client left and the handler let that propagate, as the usual
            # receive loop does. That is how a session ends, not a failure of it.
            if session.close_code is None:
                session.close_code = exc.code
            raise
        except Exception as exc:
            session.error = exc
            if session.close_code is None:
                session.close_code = 1006
            raise
        finally:
            check_pools()
            try:
                self._finalize_session(session)
            finally:
                state.close()

    async def _receive_message(self, session: _Session, receive: Receive) -> Message:
        message = await receive()
        message_type = message["type"]
        if message_type == "websocket.receive":
            session.messages_received += 1
            session.bytes_received += _ws_frame_bytes(message)
            session.state.forget_unrepeated_calls()
            report_metric("websocket.messages", session.accepted_route, "received")
        elif message_type == "websocket.disconnect":
            session.close_code = int(message.get("code") or 1000)
            session.state.disconnected = True
        return message

    async def _send_message(self, session: _Session, send: Send, message: Message) -> None:
        await send(message)
        message_type = message["type"]
        if message_type == "websocket.accept":
            session.accepted = True
            # Not kept as the log line's route: a middleware may accept before routing.
            session.accepted_route = _resolve_route_template(session.scope)
            report_metric("websocket.active_sessions", session.accepted_route)
        elif message_type == "websocket.send":
            session.messages_sent += 1
            session.bytes_sent += _ws_frame_bytes(message)
            session.state.forget_unrepeated_calls()
            report_metric("websocket.messages", session.accepted_route, "sent")
        elif message_type == "websocket.close":
            session.close_code = int(message.get("code") or 1000)
        elif message_type == "websocket.http.response.start":
            session.close_code = int(message.get("status", 403))  # rejected with a response

    def _finalize_session(self, session: _Session) -> None:
        if session.accepted:
            report_metric("websocket.active_sessions", session.accepted_route, count=-1)
        finished = time.perf_counter()
        state = session.state
        # Cumulative process GC time spans a session's whole lifetime, so skip gc.pause.
        _tag_pauses(state, session.start, finished, include_gc=False)
        route_template = _extract_route_template(session.scope, state)
        if session.error is not None:
            level, outcome = logging.ERROR, "failed"
            keep_request_logs(failed=True)
        elif not session.accepted:
            level, outcome = logging.WARNING, "rejected"
        else:
            level, outcome = logging.INFO, "closed"
        report_metric("websocket.sessions", route_template, outcome)
        if self.logger.isEnabledFor(level):
            close_code = session.close_code
            if close_code is None:
                close_code = 1000 if session.accepted else 403
            event: dict[str, Any] = {
                "path": session.scope.get("path", ""),
                "client_ip": session.client_ip,
                "accepted": session.accepted,
                "close_code": close_code,
                "duration_ms": round(max(0.0, finished - session.start) * 1000, 3),
                "messages_received": session.messages_received,
                "messages_sent": session.messages_sent,
                "bytes_received": session.bytes_received,
                "bytes_sent": session.bytes_sent,
            }
            _attach_state_fields(event, route_template, state)
            self.logger.log(
                level, f"websocket.{outcome}", exc_info=session.error, extra={"event": event}
            )
        self._emit_request_diagnostics("WS", route_template, state)

    def _emit_request_diagnostics(
        self, metric_method: str, route_template: str, request_state: RequestState
    ) -> None:
        if request_state.statements:
            self._report_repeated_statement(
                metric_method, route_template, request_state
            )
        if request_state.http_targets:
            self._report_repeated_statement(
                metric_method, route_template, request_state, kind="http"
            )
        if request_state.slow_query is not None:
            fingerprint, seconds, origin = request_state.slow_query
            self._warn_once(
                "db.slow_query",
                metric_method,
                route_template,
                fingerprint,
                {"statement_fingerprint": fingerprint, "duration_ms": round(seconds * 1000),
                 **origin},
            )
        held = request_state.check_held_connection()
        if held is not None:
            name, details = held
            self._warn_once(
                name, metric_method, route_template, str(details.get("target", "")), details
            )
        if request_state.gc_pause_seconds is not None:
            report_metric("gc.pause")

    def _observe_response(self, exchange: _Exchange, duration_seconds: float) -> None:
        if not isinstance(self.metrics_backend, NoopMetricsBackend):
            self.metrics_recorder.observe(
                method=exchange.method if exchange.method in _HTTP_METHODS else "_OTHER",
                path=_extract_route_template(exchange.scope, exchange.state),
                status_code=exchange.status_code,
                duration_seconds=max(0.0, duration_seconds),
                scope=exchange.scope,
            )
        if _METRIC_HOOKS:
            self.metrics_recorder.emit_hooks(
                scope=exchange.scope,
                status_code=exchange.status_code,
                duration_seconds=duration_seconds,
            )

    def _report_repeated_statement(
        self,
        method: str,
        route: str,
        state: RequestState,
        *,
        warn: bool = True,
        kind: CallKind = "db",
    ) -> None:
        """Warn once per method, route and statement/target when a call runs once per item (N+1)."""
        repeated = state.most_repeated_statement(kind)
        if repeated is None:
            return
        statement, count, origin = repeated
        if count < _N_PLUS_ONE_MIN_REPEATS:
            return
        diagnostic = f"{kind}.n_plus_one"
        fingerprint_key = "statement_fingerprint" if kind == "db" else "target_fingerprint"
        if kind == "db":
            state.add_diagnostic(diagnostic, {
                "count": count, "threshold": _N_PLUS_ONE_MIN_REPEATS,
                fingerprint_key: statement, **origin,
            })
        if not warn:
            return
        self._warn_once(
            diagnostic,
            method,
            route,
            statement,
            {fingerprint_key: statement, "count": count, **origin},
        )

    def _warn_once(
        self,
        diagnostic: str,
        method: str,
        route: str,
        dedup_id: str,
        details: dict[str, str | int],
    ) -> None:
        report_metric(diagnostic, route)
        key = (diagnostic, method, route, dedup_id)
        if key in self._reported_statements:
            return
        if len(self._reported_statements) >= _MAX_REPORTED_STATEMENTS:
            del self._reported_statements[next(iter(self._reported_statements))]
        self._reported_statements[key] = None
        self.logger.warning(
            diagnostic,
            extra={"event": {"method": method, "route": route, **details}},
        )


def _run_in(context: Context, function: Callable[..., None], *args: Any) -> None:
    """Call *function* in *context*, and keep the context variables that it sets.

    Sentry's logging handler sets one, to not report the same exception again when it
    gets to the server.
    """
    before = context.copy()
    context.run(function, *args)
    for variable, value in context.items():
        if variable not in before or before[variable] is not value:
            variable.set(value)


def _finish_all(unanswered: list[tuple[RequestLoggingMiddleware, _Exchange]]) -> None:
    while unanswered:
        middleware, exchange = unanswered.pop(0)
        middleware._finish(exchange)


async def _let_response_leave() -> None:
    """Let the event loop send a finished response before its log line is built.

    uvloop sends what was written once the current task pauses. Without this, the client
    waits for the log line too. Without a line to build, the pause costs more than it saves.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:  # trio, which allows no bare pause
        return
    await asyncio.sleep(0)


def _is_last_body(message: Message) -> bool:
    # A server such as Granian can send a file by itself, given its path.
    return message["type"] == "http.response.pathsend" or (
        message["type"] == "http.response.body" and not message.get("more_body", False)
    )


async def _send_to_server(send: Send, message: Message) -> None:
    """Send *message*. A server starts the connection's next request with the last one."""
    if _is_last_body(message):
        await call_server(send, message)
    else:
        await send(message)


class ResponseObserver:
    """Completes the requests that something outside ``RequestLoggingMiddleware`` answers.

    That is ``ServerErrorMiddleware``, always outermost, after an exception, or a
    middleware added later: one that catches the exception, or one that answers by itself,
    as CORS, authentication and timeout middleware do. So this wraps the whole stack, for
    the request ID, log line and metrics to match what the client got.
    """

    app: ASGIApp
    middleware: RequestLoggingMiddleware

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        outer_context = enter_request_context()
        try:
            if scope["type"] == "http":
                await self._observe(scope, receive, send)
            else:
                await self.app(scope, receive, send)
        finally:
            restore_request_context(outer_context)

    async def _observe(self, scope: Scope, receive: Receive, send: Send) -> None:
        receive, send = partial(call_server, receive), partial(_send_to_server, send)
        answer = scope[_ANSWER_KEY] = _Answer(start=time.perf_counter())

        async def observed_send(message: Message) -> None:
            starts = (
                message["type"] == "http.response.start"
                and answer.status_code is None
                and not answer.over
            )
            if starts:
                answer.status_code = int(message.get("status", 500))
                if answer.exchange is None:
                    self._begin_late(scope, answer)
                elif answer.attempt is None:
                    # The endpoint is still busy, so this comes from a timeout middleware.
                    message = self.middleware._with_request_id(message, answer.exchange)
            forward = send
            for middleware, exchange in answer.unanswered:
                forward = partial(middleware._send, exchange, forward)
            try:
                await forward(message)
            except BaseException:
                if starts:
                    answer.status_code = None  # it didn't get to the client
                raise
            if _is_last_body(message) and answer.finished_at is None:
                answer.finished_at = time.perf_counter()

        try:
            await self.app(scope, receive, observed_send)
        except Exception as exc:
            for _, exchange in answer.unanswered:
                if exchange.error is None:
                    exchange.error, exchange.traceback = exc, exc.__traceback__
            raise
        finally:
            _finish_all(answer.unanswered)
            answer.over = True
            # Else scope -> answer -> exchange -> scope keeps the request in memory until the
            # garbage collector finds the cycle.
            answer.exchange = None

    def _begin_late(self, scope: Scope, answer: _Answer) -> None:
        """Observe a request from its response on, as nothing before that passed it on."""
        context = copy_context()
        exchange = answer.exchange = context.run(self.middleware._begin, scope, answer.start)
        exchange.context = context
        answer.unanswered.append((self.middleware, exchange))


def install_response_observer(app: Starlette) -> ResponseObserver:
    """Wrap the middleware stack that *app* builds in a ``ResponseObserver``."""
    build_stack = app.build_middleware_stack
    observer = ResponseObserver()

    def build_middleware_stack() -> ASGIApp:
        observer.app = build_stack()
        # OpenTelemetry's instrumentation skips an app whose outermost middleware
        # isn't a ServerErrorMiddleware, so keep it one.
        return ServerErrorMiddleware(observer)

    app.build_middleware_stack = build_middleware_stack  # type: ignore[method-assign]
    return observer


__all__ = ["RequestLoggingMiddleware", "install_response_observer"]
