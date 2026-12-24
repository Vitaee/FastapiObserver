from __future__ import annotations

import hashlib
import json
import logging
import traceback
from datetime import datetime, timezone
from collections.abc import Mapping
from types import TracebackType
from typing import Any, Callable

from .._version import __version__
from ..config import ObservabilitySettings
from ..plugins import apply_log_enrichers
from ..request_context import get_request_id, get_span_id, get_trace_id, get_user_context
from ..security import SecurityPolicy, sanitize_record
from ..security.redaction import redact_error_text
from ..utils import safe_str
from .queueing import MAX_MESSAGE_CHARS, format_message
from .volume import count_log_bytes

LOG_SCHEMA_VERSION = "1.0.0"


class StructuredJsonFormatter(logging.Formatter):
    """Serialize log records into structured JSON.

    Fields include service identity, request ID, trace/span IDs for
    correlation, and user context.  Plugin enrichers are applied unless
    the record has ``_skip_enrichers`` set.

    Without ``settings``, settings and security policy are read from the
    environment, so ``logging.config.dictConfig`` can build it by name
    (``{"()": "fastapiobserver.StructuredJsonFormatter"}``), as server log
    configs for gunicorn and Granian do.
    """

    def __init__(
        self,
        settings: ObservabilitySettings | None = None,
        security_policy: SecurityPolicy | None = None,
        *,
        enrich_event: (
            Callable[[dict[str, object]], Mapping[str, object] | dict[str, object]] | None
        ) = None,
        sanitize_payload: (
            Callable[[dict[str, Any], SecurityPolicy], Mapping[str, Any] | dict[str, Any]]
            | None
        ) = None,
    ) -> None:
        super().__init__()
        if settings is None:
            settings = ObservabilitySettings.from_env()
            security_policy = security_policy or SecurityPolicy.from_env()
        self.settings = settings
        self.security_policy = security_policy or SecurityPolicy()
        self._enrich_event = enrich_event or apply_log_enrichers
        self._sanitize_payload = sanitize_payload or sanitize_record

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": format_message(record),
            "app_name": self.settings.app_name,
            "service": self.settings.service,
            "environment": self.settings.environment,
            "version": self.settings.version,
            "log_schema_version": LOG_SCHEMA_VERSION,
            "library": "fastapiobserver",
            "library_version": __version__,
        }

        request_id = getattr(record, "request_id", None) or get_request_id()
        if request_id:
            payload["request_id"] = request_id

        trace_id = getattr(record, "trace_id", None) or get_trace_id()
        if trace_id:
            payload["trace_id"] = trace_id

        span_id = getattr(record, "span_id", None) or get_span_id()
        if span_id:
            payload["span_id"] = span_id

        user_context = getattr(record, "user_context", None) or get_user_context()
        if user_context:
            payload["user_context"] = user_context

        try:
            line = _json_dumps(self._complete(dict(payload), record))
        except Exception as error:
            # The line without what couldn't be written. Raising here would lose it, and
            # after a few such lines the circuit breaker would stop the whole output.
            payload.pop("user_context", None)
            payload["event"] = {"log_format_error": type(error).__name__}
            line = _json_dumps(sanitize_record(payload, self.security_policy))
        count_log_bytes(record, line)
        return line

    def _complete(self, payload: dict[str, Any], record: logging.LogRecord) -> dict[str, Any]:
        """*payload* with the application's data, enriched and redacted."""
        event = getattr(record, "event", None)
        if isinstance(event, dict):
            payload["event"] = event

        if record.exc_info:
            payload["error"] = _build_structured_error(record, self)

        if not getattr(record, "_skip_enrichers", False):
            enriched = self._enrich_event(dict(payload))
            if isinstance(enriched, Mapping):
                payload = _as_dict(enriched)
        sanitized = self._sanitize_payload(payload, self.security_policy)
        return _as_dict(sanitized) if isinstance(sanitized, Mapping) else payload


def _as_dict(value: Mapping[str, Any]) -> dict[str, Any]:
    # Both steps already return fresh dicts; only copy other mapping types.
    return value if type(value) is dict else dict(value)


def _json_dumps(payload: dict[str, Any]) -> str:
    try:
        return json.dumps(payload, default=safe_str, allow_nan=False)
    except ValueError:
        # JSON has no NaN or Infinity, and log stores reject a line that holds one.
        line = json.dumps(payload, default=safe_str)
        return json.dumps(json.loads(line, parse_constant=lambda _: None))


def _build_structured_error(
    record: logging.LogRecord,
    formatter: logging.Formatter,
) -> dict[str, str]:
    exc_info = record.exc_info
    if not exc_info:
        return {"type": "", "message": "", "stacktrace": ""}

    if not isinstance(exc_info, tuple) or len(exc_info) != 3:
        return {
            "type": "Exception",
            "message": "",
            "stacktrace": "",
        }

    exc_type, exc_value, exc_tb = exc_info
    error_type = exc_type.__name__ if exc_type is not None else "Exception"
    return {
        "type": error_type,
        "message": _error_text(safe_str(exc_value)) if exc_value is not None else "",
        "stacktrace": _error_text(formatter.formatException(exc_info)),
        "fingerprint": _generate_error_fingerprint(error_type, exc_tb),
    }


def _error_text(text: str) -> str:
    """*text* redacted, and without its middle if it's longer than a log message may be.

    A stack trace starts with where the error came from and ends with what it was.
    """
    text = redact_error_text(text)
    cut = len(text) - MAX_MESSAGE_CHARS
    if cut <= 0:
        return text
    half = MAX_MESSAGE_CHARS // 2
    return f"{text[:half]}... [{cut} characters cut] ...{text[-half:]}"


def _generate_error_fingerprint(error_type: str, exc_tb: TracebackType | None) -> str:
    """Hash the exception type and the file, function and source of each frame.

    The message is left out, since it often holds IDs that differ each time the
    same bug is hit, and so are line numbers, which shift with unrelated edits.
    """
    frames = "".join(
        f"{frame.filename}:{frame.name}:{frame.line}\n" for frame in traceback.extract_tb(exc_tb)
    )
    return hashlib.sha256(f"{error_type}\n{frames}".encode("utf-8")).hexdigest()[:32]
