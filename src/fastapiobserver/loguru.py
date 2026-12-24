from __future__ import annotations

import logging
import pickle
from types import TracebackType
from typing import Any, Callable

from .logging.filters import RequestIdFilter, TraceContextFilter
from .utils import lazy_import

_LOGGER = logging.getLogger("fastapiobserver.loguru")
_BRIDGE_MARKER = "_fastapiobserver_loguru_bridge"
_REQUEST_CONTEXT = "_fastapiobserver_request_context"
_CONTEXT_FILTERS = (RequestIdFilter(), TraceContextFilter())
_STANDARD_LOG_RECORD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__)


def build_loguru_to_stdlib_sink(
    *,
    stdlib_logger_name: str | None = None,
    include_extra: bool = True,
) -> Callable[[Any], None]:
    """Build a Loguru sink that forwards records into stdlib logging.

    This lets existing Loguru users keep ``logger.bind(...).info(...)`` calls
    while routing output through fastapi-observer's queue/sanitization pipeline.
    """

    def _sink(message: Any) -> None:
        record = getattr(message, "record", None)
        if not isinstance(record, dict):
            return

        raw_extra = record.get("extra")
        extra: dict[str, Any]
        if isinstance(raw_extra, dict):
            extra = dict(raw_extra)
        else:
            extra = {}

        # Guard against accidental recursive bridges in mixed logging setups.
        if bool(extra.get(_BRIDGE_MARKER)):
            return

        record_logger_name = str(record.get("name") or "")
        logger_name = _resolve_logger_name(stdlib_logger_name, record_logger_name)
        stdlib_logger = logging.getLogger(logger_name)
        level = record["level"]
        if not stdlib_logger.isEnabledFor(level.no):
            return
        stdlib_record = stdlib_logger.makeRecord(
            logger_name,
            level.no,
            record["file"].path,
            record["line"],
            record["message"],
            (),
            _extract_exc_info(record.get("exception")),
            record["function"],
        )
        if stdlib_record.levelname == f"Level {level.no}":
            stdlib_record.levelname = level.name  # Loguru's own, such as SUCCESS
        # Not with extra=, which raises for names like "message" and those that the
        # application's record factory sets.
        vars(stdlib_record).update(record.get(_REQUEST_CONTEXT, {}))
        vars(stdlib_record).update(_build_stdlib_extra(extra, include_extra=include_extra))
        stdlib_logger.handle(stdlib_record)

    return _sink


def install_loguru_bridge(
    *,
    stdlib_logger_name: str | None = None,
    level: str | int = 0,
    include_extra: bool = True,
    enqueue: bool = False,
    catch: bool = True,
) -> int:
    """Install a Loguru -> stdlib bridge and return the Loguru handler id.

    Loguru's own handlers stay, such as its default one, which writes each line to stderr
    without redaction. Call ``logger.remove()`` first to drop them.

    fastapi-observer writes logs from a queue already, so ``enqueue=True`` is only for
    logging from several processes. Those lines keep their request ID, user and trace,
    but ``OBS_LOG_SAMPLE_RATE`` and ``OBS_LOG_LEVEL_ON_ERROR`` don't see their request.
    """
    loguru_logger = lazy_import(
        "loguru",
        "logger",
        package_hint="fastapi-observer[loguru]",
    )
    sink = build_loguru_to_stdlib_sink(
        stdlib_logger_name=stdlib_logger_name,
        include_extra=include_extra,
    )
    handler_id = int(
        loguru_logger.add(
            sink,
            level=level,
            filter=_capture_request_context if enqueue else None,
            enqueue=enqueue,
            catch=catch,
        )
    )
    _LOGGER.info(
        "loguru.bridge.installed",
        extra={
            "event": {
                "handler_id": handler_id,
                "target_logger": stdlib_logger_name or "<record.name>",
                "include_extra": include_extra,
                "enqueue": enqueue,
            },
            "_skip_enrichers": True,
        },
    )
    return handler_id


def remove_loguru_bridge(handler_id: int) -> None:
    """Remove a previously installed Loguru bridge handler."""
    loguru_logger = lazy_import(
        "loguru",
        "logger",
        package_hint="fastapi-observer[loguru]",
    )
    loguru_logger.remove(int(handler_id))


def _capture_request_context(record: dict[str, Any]) -> bool:
    """A Loguru filter that stores on *record* what the log filters read from the request.

    Loguru calls it on the thread that logs. Its queue then takes the record to
    another thread, where the request can't be seen.
    """
    seen = logging.makeLogRecord({})
    for context_filter in _CONTEXT_FILTERS:
        context_filter.filter(seen)
    context = {
        name: value for name, value in vars(seen).items() if name not in _STANDARD_LOG_RECORD_ATTRS
    }
    try:
        pickle.dumps(context)
    except Exception:
        # Loguru pickles the record, and would lose the line.
        context["user_context"] = None
    record[_REQUEST_CONTEXT] = context
    return True


def _resolve_logger_name(configured_name: str | None, record_name: str) -> str:
    if configured_name is not None:
        candidate = configured_name.strip()
        if candidate:
            return candidate
    candidate = record_name.strip()
    if candidate:
        return candidate
    return "loguru"


def _build_stdlib_extra(
    extra: dict[str, Any],
    *,
    include_extra: bool,
) -> dict[str, Any]:
    forwarded_extra: dict[str, Any] = {_BRIDGE_MARKER: True}
    if not include_extra:
        return forwarded_extra

    for key, value in extra.items():
        normalized_key = str(key)
        if normalized_key == _BRIDGE_MARKER:
            continue
        if normalized_key in _STANDARD_LOG_RECORD_ATTRS:
            continue
        forwarded_extra[normalized_key] = value
    return forwarded_extra


def _extract_exc_info(
    exception: Any,
) -> tuple[type[BaseException], BaseException, TracebackType | None] | None:
    if exception is None:
        return None

    exc_type = getattr(exception, "type", None)
    exc_value = getattr(exception, "value", None)
    exc_traceback = getattr(exception, "traceback", None)
    if not isinstance(exc_type, type):
        return None
    if not issubclass(exc_type, BaseException):
        return None
    if not isinstance(exc_value, BaseException):
        return None
    if exc_traceback is not None and not isinstance(exc_traceback, TracebackType):
        return None
    return exc_type, exc_value, exc_traceback


__all__ = [
    "build_loguru_to_stdlib_sink",
    "install_loguru_bridge",
    "remove_loguru_bridge",
]
