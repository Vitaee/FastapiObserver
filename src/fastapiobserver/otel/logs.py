"""OTLP log export with sanitization support."""

from __future__ import annotations

import logging
import sys
from typing import Any, Callable

from fastapi import FastAPI

from ..config import ObservabilitySettings
from ..logging.formatter import StructuredJsonFormatter
from ..logging.queueing import STANDARD_RECORD_ATTRS
from ..logging.snapshot import snapshot_error
from ..security import SecurityPolicy, sanitize_record
from ..utils import endpoint_for_log, safe_str
from .lifecycle import flush_on_app_shutdown
from .resource import (
    build_otlp_exporter,
    create_otel_resource,
    has_configured_provider,
    import_otel_module,
)
from .settings import OTelLogsSettings, OTelSettings

_LOGGER = logging.getLogger("fastapiobserver.otel")
_OTLP_LOG_PROCESSOR_KEYS_ATTR = "_fastapiobserver_otlp_log_processor_keys"


class _SanitizingOTLPLogHandler(logging.Handler):
    """Wrap OTLP LoggingHandler and sanitize custom record attributes.

    This ensures OTLP-exported log attributes follow the same security policy
    as structured JSON sink output.
    """

    def __init__(
        self,
        delegate: logging.Handler,
        *,
        security_policy: SecurityPolicy,
        only_output: bool = False,
    ) -> None:
        super().__init__(level=delegate.level)
        self._delegate = delegate
        self._security_policy = security_policy
        self._only_output = only_output
        self._otel_context = import_otel_module("opentelemetry.context")
        self._otel_trace = import_otel_module("opentelemetry.trace")
        import_otel_module("opentelemetry.instrumentation.utils")  # for TraceContextFilter

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if getattr(record, "_otel_suppressed", False):
                # An export caused this record. Exporting it would cause the next
                # one, and a flush, which runs until nothing is left, wouldn't end.
                if self._only_output:
                    print(self.format(record), file=sys.stderr)
                return
            sanitized_record = logging.makeLogRecord(record.__dict__.copy())
            span_context = sanitized_record.__dict__.pop("_otel_span_context", None)
            # Formatted here rather than by the delegate, so the body keeps its `error` once
            # exc_info is taken off below. And from the values as they were logged, if the
            # formatter redacts them in the same way: a hash would be hashed again.
            body = None
            if self.formatter is not None and self._redacts_alike(self.formatter):
                body = self.formatter.format(sanitized_record)
            error = sanitized_record.__dict__.pop("_error", None)
            _sanitize_record_custom_attributes(
                sanitized_record,
                self._security_policy,
            )
            if body is None and self.formatter is not None:
                body = self.formatter.format(sanitized_record)
            if body is not None:
                sanitized_record.msg, sanitized_record.args = body, None
            if sanitized_record.exc_info:
                _move_exception_to_attributes(sanitized_record, error)
            for name in sanitized_record.__dict__.keys() - STANDARD_RECORD_ATTRS:
                sanitized_record.__dict__[name] = _for_otlp(sanitized_record.__dict__[name])
            # Records are exported on the queue's listener thread, where no span
            # is current, so OpenTelemetry would give them no trace. Make the
            # span the record was created in current while it's exported.
            if span_context is None:
                self._delegate.emit(sanitized_record)
                return
            span = self._otel_trace.NonRecordingSpan(span_context)
            token = self._otel_context.attach(self._otel_trace.set_span_in_context(span))
            try:
                self._delegate.emit(sanitized_record)
            finally:
                self._otel_context.detach(token)
        except Exception:
            self.handleError(record)

    def _redacts_alike(self, formatter: logging.Formatter) -> bool:
        """Whether *formatter* redacts what it writes just as the attributes are redacted here."""
        return (
            type(formatter) is StructuredJsonFormatter
            and formatter._sanitize_payload is sanitize_record
            and formatter.security_policy == self._security_policy
        )

    def flush(self) -> None:
        self._delegate.flush()

    def close(self) -> None:
        try:
            self._delegate.close()
        finally:
            super().close()


def install_otel_logs(
    settings: ObservabilitySettings,
    otel_logs_settings: OTelLogsSettings,
    *,
    app: FastAPI | None = None,
    otel_settings: OTelSettings | None = None,
    security_policy: SecurityPolicy | None = None,
) -> logging.Handler | None:
    """Configure ``LoggerProvider`` with OTLP export for structured logs.

    Uses the same OTel resource attributes as traces to ensure
    consistent service identity across all signals.

    Returns the ``LoggingHandler`` so that the caller can route it
    through the existing ``QueueListener`` pipeline, ensuring filters
    (request ID, trace context) and sanitization are applied
    consistently to both local JSON and OTLP logs.
    """
    if otel_logs_settings.logs_mode == "local_json":
        return None

    try:
        otel_logs_sdk = import_otel_module("opentelemetry.sdk.logs", "opentelemetry.sdk._logs")
        otel_logs_export = import_otel_module(
            "opentelemetry.sdk.logs.export", "opentelemetry.sdk._logs.export"
        )
        otel_log_api = import_otel_module("opentelemetry.logs", "opentelemetry._logs")
        otel_log_handler = import_otel_module("opentelemetry.instrumentation.logging.handler")
    except RuntimeError:
        _LOGGER.warning(
            "otel.logs.sdk_unavailable",
            extra={
                "event": {
                    "message": "OTLP log export requires fastapi-observer[otel].",
                },
                "_skip_enrichers": True,
            },
        )
        return None

    policy = security_policy or SecurityPolicy()
    processor_key = (
        otel_logs_settings.protocol,
        otel_logs_settings.otlp_endpoint or "__default__",
    )

    def build_processor() -> Any:
        return otel_logs_export.BatchLogRecordProcessor(
            build_otlp_exporter("logs", otel_logs_settings)
        )

    logger_provider = otel_log_api.get_logger_provider()
    provider_owned = not has_configured_provider(logger_provider)
    if provider_owned:
        # Re-use resource from trace settings when available.
        trace_otel = otel_settings or OTelSettings(
            service_name=settings.service,
            service_version=settings.version,
            environment=settings.environment,
        )
        logger_provider = otel_logs_sdk.LoggerProvider(
            resource=create_otel_resource(settings, trace_otel)
        )
        if not _attach_log_processor_once(logger_provider, processor_key, build_processor):
            _LOGGER.warning(
                "otel.logs.processor_attach.failed",
                extra={"_skip_enrichers": True},
            )
            return None
        otel_log_api.set_logger_provider(logger_provider)
    elif otel_logs_settings.otlp_endpoint and not _attach_log_processor_once(
        logger_provider, processor_key, build_processor
    ):
        _LOGGER.warning(
            "otel.logs.external_provider_without_processor_hook",
            extra={
                "event": {
                    "provider_class": logger_provider.__class__.__name__,
                },
                "_skip_enrichers": True,
            },
        )

    # Build the handler directly: LoggingInstrumentor().instrument() would also
    # attach it to the root logger, bypassing the queue and redaction. The
    # caller routes this one through the QueueListener pipeline instead.
    raw_handler = otel_log_handler.LoggingHandler(
        level=logging.NOTSET,
        logger_provider=logger_provider,
        log_code_attributes=True,  # the SDK handler always added code.* attributes
    )
    otel_handler = _SanitizingOTLPLogHandler(
        raw_handler,
        security_policy=policy,
        only_output=otel_logs_settings.logs_mode == "otlp",
    )
    flush_on_app_shutdown(app, logger_provider)
    _LOGGER.info(
        "otel.logs.installed",
        extra={
            "event": {
                "logs_mode": otel_logs_settings.logs_mode,
                "endpoint": endpoint_for_log(otel_logs_settings.otlp_endpoint) or "default",
                "provider_class": logger_provider.__class__.__name__,
            },
            "_skip_enrichers": True,
        },
    )
    return otel_handler


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _attach_log_processor_once(
    logger_provider: Any,
    key: tuple[str, str],
    build_processor: Callable[[], Any],
) -> bool:
    """Add an OTLP processor unless one for ``key`` is already attached."""
    keys: set[tuple[str, str]] = getattr(logger_provider, _OTLP_LOG_PROCESSOR_KEYS_ATTR, set())
    if key in keys:
        return True
    try:
        logger_provider.add_log_record_processor(build_processor())
        setattr(logger_provider, _OTLP_LOG_PROCESSOR_KEYS_ATTR, keys | {key})
    except Exception:
        return False
    return True


def _sanitize_record_custom_attributes(
    record: logging.LogRecord,
    policy: SecurityPolicy,
) -> None:
    custom_attributes = {
        key: value
        for key, value in record.__dict__.items()
        if key not in STANDARD_RECORD_ATTRS
    }
    if not custom_attributes:
        return

    sanitized_attributes = sanitize_record(custom_attributes, policy)
    for key in custom_attributes:
        record.__dict__.pop(key, None)
    for key, value in sanitized_attributes.items():
        record.__dict__[key] = value


def _for_otlp(value: Any) -> Any:
    """*value* in the types that OTLP has: numbers of 64 bits and text in UTF-8.

    The exporter would leave out the whole attribute for one value inside that doesn't
    fit, and log a traceback.
    """
    if isinstance(value, dict):
        return {_for_otlp(key): _for_otlp(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_for_otlp(item) for item in value]
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode()
    if isinstance(value, int) and not -(2**63) <= value < 2**63:
        return safe_str(value)
    return value if isinstance(value, (int, float, bytes, type(None))) else safe_str(value)


def _move_exception_to_attributes(
    record: logging.LogRecord, error: dict[str, str] | None
) -> None:
    """Replace ``exc_info`` with OpenTelemetry's ``exception.*`` attributes, as
    the JSON line's ``error`` has them: from ``exc_info``, the delegate would
    export the exception's text with any URL credentials in it."""
    error = error or snapshot_error(record.exc_info)
    for key in ("type", "message", "stacktrace"):
        if error.get(key):
            record.__dict__[f"exception.{key}"] = error[key]
    record.exc_info = None
