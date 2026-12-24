from __future__ import annotations

import json
import logging
import logging.config
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from fastapiobserver import ObservabilitySettings, SecurityPolicy
from fastapiobserver.logging import LOG_SCHEMA_VERSION
from fastapiobserver import __version__ as package_version
from fastapiobserver.logging import (
    StructuredJsonFormatter,
    flush_logging,
    get_sink_circuit_breaker_stats,
    shutdown_logging,
)
from fastapiobserver.plugins import register_log_filter
from fastapiobserver.request_context import set_request_id, set_user_context
from tests.helpers import capture_logs


def test_structured_log_schema_contract() -> None:
    settings = ObservabilitySettings(
        app_name="orders-api",
        service="orders",
        environment="test",
        version="1.2.3",
    )
    formatter = StructuredJsonFormatter(settings, security_policy=SecurityPolicy())

    set_request_id("req-123")
    set_user_context({"user_id": "42", "password": "secret"})

    record = logging.LogRecord(
        name="tests.logger",
        level=logging.INFO,
        pathname=__file__,
        lineno=20,
        msg="hello world",
        args=(),
        exc_info=None,
    )
    record.event = {"headers": {"authorization": "Bearer token"}}

    payload = json.loads(formatter.format(record))

    for required_key in (
        "timestamp",
        "level",
        "logger",
        "message",
        "app_name",
        "service",
        "environment",
        "version",
        "log_schema_version",
        "library",
        "library_version",
        "request_id",
    ):
        assert required_key in payload

    assert payload["log_schema_version"] == LOG_SCHEMA_VERSION
    assert payload["library"] == "fastapiobserver"
    assert payload["library_version"] == package_version
    assert payload["request_id"] == "req-123"
    assert payload["event"]["headers"]["authorization"] == "***"
    assert payload["user_context"]["password"] == "***"


def test_structured_formatter_supports_injected_dependencies() -> None:
    settings = ObservabilitySettings(
        app_name="orders-api",
        service="orders",
        environment="test",
        version="1.2.3",
    )
    calls: list[str] = []

    def custom_enricher(event: dict[str, object]) -> dict[str, object]:
        calls.append("enrich")
        enriched = dict(event)
        enriched["tenant"] = "acme"
        return enriched

    def custom_sanitizer(
        event: dict[str, object],
        _policy: SecurityPolicy,
    ) -> dict[str, object]:
        calls.append("sanitize")
        sanitized = dict(event)
        sanitized["sanitized_by"] = "custom"
        return sanitized

    formatter = StructuredJsonFormatter(
        settings,
        security_policy=SecurityPolicy(),
        enrich_event=custom_enricher,
        sanitize_payload=custom_sanitizer,
    )

    record = logging.LogRecord(
        name="tests.logger",
        level=logging.INFO,
        pathname=__file__,
        lineno=20,
        msg="hello world",
        args=(),
        exc_info=None,
    )

    payload = json.loads(formatter.format(record))

    assert calls == ["enrich", "sanitize"]
    assert payload["tenant"] == "acme"
    assert payload["sanitized_by"] == "custom"


def test_queued_records_keep_exception_and_user_context() -> None:
    collector = capture_logs(
        ObservabilitySettings(app_name="test", service="test", environment="test")
    )

    set_user_context({"user_id": "42"})
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logging.getLogger("tests.queued").exception("request failed")
    shutdown_logging()

    payload = next(p for p in collector.payloads if p["logger"] == "tests.queued")
    assert payload["message"] == "request failed"
    assert payload["error"]["type"] == "RuntimeError"
    assert payload["user_context"] == {"user_id": "42"}


def test_setup_logging_again_writes_each_line_once() -> None:
    settings = ObservabilitySettings(app_name="test", service="test", environment="test")
    capture_logs(settings)
    collector = capture_logs(settings)

    logging.getLogger("tests.twice").warning("once")
    assert flush_logging()

    assert [p["message"] for p in collector.payloads if p["logger"] == "tests.twice"] == ["once"]


def test_setup_logging_applies_registered_log_filters() -> None:
    register_log_filter(
        "drop.health",
        lambda record: "health probe" not in record.getMessage(),
    )
    collector = capture_logs(
        ObservabilitySettings(app_name="test", service="test", environment="test")
    )

    logger = logging.getLogger("tests.log_filter")
    logger.info("health probe")
    logger.info("business event")
    assert flush_logging()

    messages = [p["message"] for p in collector.payloads if p["logger"] == "tests.log_filter"]
    assert messages == ["business event"]


def test_structured_formatter_emits_structured_error_payload() -> None:
    settings = ObservabilitySettings(
        app_name="orders-api",
        service="orders",
        environment="test",
        version="1.2.3",
    )
    formatter = StructuredJsonFormatter(settings, security_policy=SecurityPolicy())

    try:
        raise RuntimeError("boom")
    except RuntimeError as error:
        exc_info = (error.__class__, error, error.__traceback__)
        record = logging.LogRecord(
            name="tests.logger",
            level=logging.ERROR,
            pathname=__file__,
            lineno=200,
            msg="request.failed",
            args=(),
            exc_info=exc_info,
        )

    payload = json.loads(formatter.format(record))

    assert payload["error"]["type"] == "RuntimeError"
    assert payload["error"]["message"] == "boom"
    assert "RuntimeError: boom" in payload["error"]["stacktrace"]
    assert "fingerprint" in payload["error"]
    # The stack trace is written once, in `error`.
    assert "exc_info" not in payload


def test_error_fingerprint_groups_by_where_it_was_raised_not_by_message() -> None:
    formatter = StructuredJsonFormatter(
        ObservabilitySettings(app_name="test", service="test", environment="test")
    )

    def fingerprint(user_id: int, other_site: bool = False) -> str:
        try:
            if other_site:
                raise LookupError(f"user {user_id} not found")
            raise LookupError(f"user {user_id} not found at 0x{id(object()):x}")
        except LookupError:
            record = logging.LogRecord(
                name="test", level=logging.ERROR, pathname="", lineno=0,
                msg="error", args=(), exc_info=sys.exc_info(),
            )
        return str(json.loads(formatter.format(record))["error"]["fingerprint"])

    assert fingerprint(1) == fingerprint(2)
    assert fingerprint(1) != fingerprint(1, other_site=True)
    assert len(fingerprint(1)) == 32

def test_request_id_filter_standalone() -> None:
    from fastapiobserver.logging import RequestIdFilter
    f = RequestIdFilter()
    record = logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None)
    set_request_id("filter-req-1")
    f.filter(record)
    assert getattr(record, "request_id", None) == "filter-req-1"

def test_trace_context_filter_standalone() -> None:
    from fastapiobserver.logging import TraceContextFilter
    f = TraceContextFilter()
    record = logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None)

    assert f.filter(record)
    assert not hasattr(record, "trace_id")


def test_formatter_built_by_dictconfig_reads_settings_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Server log configs (gunicorn logconfig_dict, Granian --log-config) build the
    # formatter by name, without arguments.
    monkeypatch.setenv("OBS_APP_NAME", "orders-api")
    monkeypatch.setenv("OBS_SERVICE_NAME", "orders")
    logging.config.dictConfig({
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"json": {"()": "fastapiobserver.StructuredJsonFormatter"}},
        "handlers": {"server": {"class": "logging.NullHandler", "formatter": "json"}},
        "loggers": {"tests.server": {"handlers": ["server"], "propagate": False}},
    })
    server_logger = logging.getLogger("tests.server")
    try:
        formatter = server_logger.handlers[0].formatter
        assert formatter is not None
        record = server_logger.makeRecord(
            "tests.server", logging.INFO, __file__, 1, "Listening", (), None
        )
        payload = json.loads(formatter.format(record))
    finally:
        server_logger.handlers.clear()
    assert payload["app_name"] == "orders-api"
    assert payload["service"] == "orders"
    assert payload["message"] == "Listening"


def _logged_event_value(value: object) -> object:
    formatter = StructuredJsonFormatter(ObservabilitySettings(), security_policy=SecurityPolicy())
    record = logging.LogRecord("tests.logger", logging.INFO, __file__, 1, "order.paid", (), None)
    record.event = {"value": value}
    line = formatter.format(record)
    return json.loads(line, parse_constant=pytest.fail)["event"]["value"]


@pytest.mark.parametrize(
    ("value", "logged"),
    [
        (Decimal("19.99"), "19.99"),
        ({"a"}, ["a"]),
        (b"abc", "b'abc'"),
        (Path("/tmp/x"), "/tmp/x"),
        (2**70, 2**70),
        ([1.5, float("nan"), float("-inf")], [1.5, None, None]),
    ],
    ids=["decimal", "set", "bytes", "path", "big-int", "nan"],
)
def test_values_that_json_does_not_have_are_still_written(value: object, logged: object) -> None:
    assert _logged_event_value(value) == logged


@pytest.mark.parametrize(
    ("event", "logged"),
    [("paid", {"value": "paid"}), ([1, 2], {"value": [1, 2]}), (Counter(a=1), {"a": 1})],
)
def test_an_event_that_is_not_a_dict_is_still_written(event: object, logged: object) -> None:
    collector = capture_logs()
    logging.getLogger("tests").info("order", extra={"event": event}, stack_info=True)
    assert flush_logging()

    [line] = collector.payloads
    assert line["event"] == logged
    assert "test_an_event_that_is_not_a_dict_is_still_written" in line["stack_info"]


def test_what_a_failing_sanitizer_would_have_removed_is_not_written() -> None:
    def sanitize_payload(payload: dict[str, Any], policy: SecurityPolicy) -> dict[str, Any]:
        payload["message"] = payload["message"].replace("4111111111111111", "<card>")
        payload["user_context"]["id"]  # fails for a line outside a request
        return payload

    formatter = StructuredJsonFormatter(
        ObservabilitySettings(), sanitize_payload=sanitize_payload
    )
    record = logging.makeLogRecord({"msg": "card 4111111111111111 refused"})
    record.event = {"note": "4111111111111111"}

    line = json.loads(formatter.format(record))

    assert "4111" not in str(line)
    assert line["message"] == "<withheld: sanitize_payload failed>"
    assert line["event"] == {"log_format_error": "KeyError"}


class Unprintable(Exception):
    def __str__(self) -> str:
        raise RuntimeError("no text")

    __repr__ = __str__


def test_data_that_cannot_be_written_does_not_cost_the_line_or_stop_the_output() -> None:
    collector = capture_logs()
    log = logging.getLogger("tests")

    for _ in range(3):  # five failures in a row would open the circuit breaker
        log.info("value", extra={"event": {"a": 1, "user": Unprintable()}})
        log.info("number", extra={"event": {"huge": 10**5000}})
        try:
            raise Unprintable
        except Unprintable:
            log.exception("exception")
    assert flush_logging()

    lines = collector.payloads
    assert [line["message"] for line in lines] == ["value", "number", "exception"] * 3
    assert lines[0]["event"] == {"a": 1, "user": "<unprintable Unprintable object>"}
    assert lines[1]["event"] == {"log_format_error": "ValueError"}
    assert lines[2]["error"]["message"] == "<unprintable Unprintable object>"
    assert get_sink_circuit_breaker_stats()["collector"]["failures_total"] == 0
