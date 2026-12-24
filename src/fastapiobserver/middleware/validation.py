"""Record 422 request validation error locations and types without retaining values."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from functools import wraps
import inspect
import logging
import threading
from typing import Annotated, Any

from fastapi import FastAPI
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import TypeAdapter
from starlette.requests import Request
from starlette.types import Scope

from ..library_metrics import report_metric
from ..request_context import get_request_state, matched_route
from .events import _extract_route_template

_WRAPPED = "_fastapiobserver_validation_wrapped"
_MAX_VALIDATION_ERRORS = 16
_MAX_VALIDATION_FIELDS = 256
_LOGGER = logging.getLogger("fastapiobserver.middleware")
_FIELDS_LOCK = threading.Lock()
_known_fields: set[str] = set()
_PARAMETER_KINDS = ("path", "query", "header", "cookie", "body")
# What Pydantic itself puts in a location: the union member it tried, or a key as such.
_PYDANTIC_PARTS = frozenset({"int", "float", "str", "bool", "bytes", "none", "[key]"})
_MAX_REMEMBERED_ROUTES = 1024
_declared_by_route: dict[tuple[Any, str], frozenset[str]] = {}


def _declared_names(scope: Scope, route: str) -> frozenset[str]:
    """The names that the matched endpoint declares for its parameters and their fields.

    Any other name in an error's location is the client's: a key of a ``dict[str, int]``,
    or a field that the model forbids.
    """
    key = (scope.get("endpoint"), route)
    declared = _declared_by_route.get(key)
    if declared is None:
        names: set[str] = set()
        _add_parameter_names(getattr(matched_route(scope), "dependant", None), names)
        if len(_declared_by_route) >= _MAX_REMEMBERED_ROUTES:
            _declared_by_route.clear()
        declared = _declared_by_route[key] = frozenset(names)
    return declared


def _add_parameter_names(dependant: Any, names: set[str]) -> None:
    for kind in _PARAMETER_KINDS:
        for field in getattr(dependant, f"{kind}_params", ()):
            names.add(field.alias)
            try:
                annotation: Any = Annotated[field.field_info.annotation, field.field_info]
                adapter = TypeAdapter[Any](annotation)
                for by_alias in (True, False):
                    _add_field_names(adapter.json_schema(by_alias=by_alias), names)
            except Exception:
                pass  # a type without a JSON schema, so its fields stay unnamed
    for dependency in getattr(dependant, "dependencies", ()):
        _add_parameter_names(dependency, names)


def _add_field_names(schema: Any, names: set[str]) -> None:
    """Add the fields, models and discriminator values that a JSON schema names."""
    if isinstance(schema, dict):
        for section in ("properties", "$defs", "mapping"):
            if isinstance(schema.get(section), dict):
                names.update(schema[section])
        schema = list(schema.values())
    if isinstance(schema, list):
        for part in schema:
            _add_field_names(part, names)


def _without_client_keys(loc: Sequence[Any], declared: frozenset[str]) -> list[Any]:
    """*loc*, starting with the parameter's kind, with ``<key>`` for names nobody declared."""
    return [
        part
        if isinstance(part, int)
        or (index == 0 and part in _PARAMETER_KINDS)
        or part in declared
        or part in _PYDANTIC_PARTS
        else "<key>"
        for index, part in enumerate(loc)
    ]


def _join_loc(parts: Sequence[Any], *, collapse_indices: bool) -> str:
    out: list[str] = []
    for part in parts:
        if isinstance(part, int) and not isinstance(part, bool):
            out.append("[]" if collapse_indices else f"[{part}]")
        elif segment := str(part)[:64]:
            out.append(f".{segment}" if out else segment)
    return "".join(out)[:200] or "<unknown>"


def _format_loc(loc: Any, declared: frozenset[str]) -> tuple[str, str]:
    """Return ``(log_loc, metric_field)`` with list indices kept for logs and
    collapsed to ``[]`` for metric labels."""
    parts = _without_client_keys(loc if isinstance(loc, (tuple, list)) else (loc,), declared)
    return (
        _join_loc(parts, collapse_indices=False),
        _join_loc(parts, collapse_indices=True),
    )


def _bounded_field_label(field: str) -> str:
    with _FIELDS_LOCK:
        if field in _known_fields:
            return field
        if len(_known_fields) >= _MAX_VALIDATION_FIELDS:
            return "<other>"
        _known_fields.add(field)
        return field


def _record_validation_errors(request: Request, exc: RequestValidationError) -> None:
    try:
        raw_errors = exc.errors()
        if not isinstance(raw_errors, Sequence):
            return
        state = get_request_state()
        route = _extract_route_template(request.scope, state)
        declared = _declared_names(request.scope, route)
        details: list[dict[str, str]] = []
        for item in raw_errors[:_MAX_VALIDATION_ERRORS]:
            if not isinstance(item, Mapping):
                continue
            log_loc, metric_field = _format_loc(item.get("loc", ()), declared)
            err_type = str(item.get("type") or "validation_error")[:64]
            details.append({"loc": log_loc, "type": err_type})
            report_metric(
                "http.validation_errors", route, _bounded_field_label(metric_field)
            )
        if state is not None and details and not state.closed:
            state.validation_errors = details
    except Exception:
        # Diagnostics must never fail the exception handler they observe.
        _LOGGER.debug("validation_errors.not_recorded", exc_info=True)


def _wrap_validation_handler(handler: Callable[..., Any]) -> Callable[..., Any]:
    if getattr(handler, _WRAPPED, False):
        return handler

    @wraps(handler)
    async def async_wrapper(request: Request, exc: RequestValidationError) -> Any:
        _record_validation_errors(request, exc)
        return await handler(request, exc)

    @wraps(handler)
    def sync_wrapper(request: Request, exc: RequestValidationError) -> Any:
        _record_validation_errors(request, exc)
        return handler(request, exc)

    # A handler can also be an object with an async __call__().
    is_async = any(map(inspect.iscoroutinefunction, (handler, getattr(handler, "__call__", None))))
    wrapped = async_wrapper if is_async else sync_wrapper
    setattr(wrapped, _WRAPPED, True)
    return wrapped


def install_validation_error_observer(app: FastAPI) -> None:
    """Wrap ``RequestValidationError`` handling on *app* to record ``loc`` and ``type``."""
    current = app.exception_handlers.get(
        RequestValidationError, request_validation_exception_handler
    )
    app.exception_handlers[RequestValidationError] = _wrap_validation_handler(current)

    original_add = app.add_exception_handler
    if not getattr(original_add, _WRAPPED, False):

        @wraps(original_add)
        def add_exception_handler(
            exc_class_or_status_code: int | type[Exception],
            handler: Callable[..., Any],
        ) -> None:
            if (
                isinstance(exc_class_or_status_code, type)
                and issubclass(exc_class_or_status_code, RequestValidationError)
            ):
                handler = _wrap_validation_handler(handler)
            original_add(exc_class_or_status_code, handler)

        setattr(add_exception_handler, _WRAPPED, True)
        app.add_exception_handler = add_exception_handler  # type: ignore[method-assign]


__all__ = ["install_validation_error_observer"]
