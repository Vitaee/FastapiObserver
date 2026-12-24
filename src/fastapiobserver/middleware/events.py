from __future__ import annotations

from typing import Any
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match
from starlette.types import Scope

from ..logging.snapshot import MAX_MESSAGE_CHARS
from ..request_context import UNMATCHED_ROUTE, RequestState, get_request_state, route_template
from ..routes import iter_routes
from ..security import SecurityPolicy
from ..security.redaction import redact_body, redact_error_text
from ..utils import safe_str


def _sanitize_exception_message(msg: str, *, max_length: int = 512) -> str:
    """Exception text without credentials or data values, cut to *max_length*.

    Cut before too: this runs on the event loop, and a message can be megabytes long.
    """
    return redact_error_text(msg[:MAX_MESSAGE_CHARS])[:max_length]

class _RequestEventBuilder:
    def __init__(self, policy: SecurityPolicy) -> None:
        self.policy = policy

    def build(
        self,
        *,
        method: str,
        path: str,
        status_code: int,
        duration_seconds: float,
        client_ip: str | None,
        request_body: str | None,
        response_body: str | None,
        error_type: str,
        exception: Exception | None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {
            "method": method,
            "path": path,
            "status_code": status_code,
            "duration_ms": round(duration_seconds * 1000, 3),
            "client_ip": client_ip,
            "error_type": error_type,
            # OpenTelemetry semantic-convention aliases for interoperability.
            "http.request.method": method,
            "url.path": path,
            "http.response.status_code": status_code,
        }
        # Redaction below matches keys, and a body is one string value.
        if request_body is not None:
            event["request_body"] = redact_body(request_body, self.policy)
        if response_body is not None:
            event["response_body"] = redact_body(response_body, self.policy)
        if exception is not None:
            event["exception_class"] = exception.__class__.__name__
            event["exception_message"] = _sanitize_exception_message(safe_str(exception))
        # Redacted with the rest of the line where it's written or exported
        # (decision record 0004), on the log thread instead of the request's.
        return event


def _classify_error(status_code: int, error: Exception | None) -> str:
    if error is not None:
        if isinstance(error, StarletteHTTPException):
            if error.status_code >= 500:
                return "server_error_exception"
            if error.status_code >= 400:
                return "client_error_exception"
        return "unhandled_exception"
    if status_code >= 500:
        return "server_error"
    if status_code >= 400:
        return "client_error"
    return "ok"


def _extract_route_template(scope: Scope, state: RequestState | None = None) -> str:
    """Return the metrics ``path`` label: the matched route template if known.

    After routing, the scope holds the matched route's template (e.g.
    ``/users/{user_id}``). FastAPI doesn't record plain Starlette routes, such
    as ones added with ``add_route()``, so those are matched here. Anything
    else reached no route, such as scanners, CORS preflights or requests an auth
    middleware rejected, and shares ``UNMATCHED_ROUTE`` instead of adding a time
    series per URL.
    """
    state = state if state is not None else get_request_state()
    if state is not None and state.scope is scope and state.resolved_route is not None:
        return state.resolved_route
    template = _resolve_route_template(scope)
    if state is not None and state.scope is scope:
        state.resolved_route = template
    return template


def _resolve_route_template(scope: Scope) -> str:
    template = route_template(scope)
    if template:
        return template
    routes = getattr(scope.get("app"), "routes", ()) if scope.get("endpoint") is not None else ()
    # A mount shortens the path that routes see. These are the routes outside it.
    outer_scope = {**scope, "root_path": scope.get("app_root_path", scope.get("root_path", ""))}
    for route in iter_routes(routes):
        path = getattr(route, "path", None)
        if path and route.matches(outer_scope)[0] is not Match.NONE:
            return str(path)
    return UNMATCHED_ROUTE

__all__ = [
    "UNMATCHED_ROUTE",
    "_RequestEventBuilder",
    "_classify_error",
    "_extract_route_template",
    "_sanitize_exception_message",
]
