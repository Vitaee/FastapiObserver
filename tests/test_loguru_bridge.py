from __future__ import annotations

import logging
import threading
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fastapiobserver import install_observability, set_user_context
from fastapiobserver.logging import flush_logging, volume
from fastapiobserver.loguru import install_loguru_bridge, remove_loguru_bridge
from tests.helpers import capture_logs


def _forwarded(caplog: pytest.LogCaptureFixture, name: str, message: str) -> logging.LogRecord:
    [record] = [r for r in caplog.records if r.name == name and r.getMessage() == message]
    return record


def test_loguru_bridge_forwards_message_and_extra_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    loguru = pytest.importorskip("loguru")
    logger_name = "tests.loguru.bridge"
    bridge_id = install_loguru_bridge(stdlib_logger_name=logger_name, include_extra=True)

    try:
        with caplog.at_level(logging.DEBUG, logger=logger_name):
            loguru.logger.bind(
                request_id="req-123",
                event={"kind": "bridge"},
            ).info("hello from loguru")
    finally:
        remove_loguru_bridge(bridge_id)

    record = _forwarded(caplog, logger_name, "hello from loguru")
    assert getattr(record, "request_id", None) == "req-123"
    assert getattr(record, "event", None) == {"kind": "bridge"}


def test_loguru_bridge_forwards_exception_info(caplog: pytest.LogCaptureFixture) -> None:
    loguru = pytest.importorskip("loguru")
    logger_name = "tests.loguru.exception"
    bridge_id = install_loguru_bridge(stdlib_logger_name=logger_name)

    try:
        with caplog.at_level(logging.DEBUG, logger=logger_name):
            try:
                raise RuntimeError("boom")
            except RuntimeError:
                loguru.logger.exception("loguru failed")
    finally:
        remove_loguru_bridge(bridge_id)

    record = _forwarded(caplog, logger_name, "loguru failed")
    assert record.exc_info is not None
    assert record.exc_info[0] is RuntimeError


def test_loguru_bridge_forwards_any_keyword_name(caplog: pytest.LogCaptureFixture) -> None:
    loguru = pytest.importorskip("loguru")
    logger_name = "tests.loguru.names"
    bridge_id = install_loguru_bridge(stdlib_logger_name=logger_name)

    try:
        with caplog.at_level(logging.DEBUG, logger=logger_name):
            loguru.logger.success("saved {message} at {asctime}", message="draft", asctime="noon")
    finally:
        remove_loguru_bridge(bridge_id)

    record = _forwarded(caplog, logger_name, "saved draft at noon")
    assert (record.levelname, record.levelno) == ("SUCCESS", 25)
    assert (record.pathname, record.funcName) == (
        __file__, "test_loguru_bridge_forwards_any_keyword_name",
    )


@pytest.mark.parametrize(
    ("user", "logged_user"),
    [({"id": "u-1"}, {"id": "u-1"}), ({"id": "u-1", "unpicklable": threading.Lock()}, None)],
)
def test_enqueued_lines_keep_the_context_of_their_request(
    user: dict[str, Any], logged_user: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    loguru = pytest.importorskip("loguru")
    trace = pytest.importorskip("opentelemetry.trace")
    span = trace.NonRecordingSpan(trace.SpanContext(trace_id=1, span_id=2, is_remote=False))
    monkeypatch.setattr(volume, "COUNTING", True)
    app = FastAPI()

    @app.get("/enqueued/{item_id}")
    def read_item(item_id: str) -> None:
        set_user_context(user)
        with trace.use_span(span):
            loguru.logger.info("item.read")

    install_observability(app, metrics_enabled=False)
    collector = capture_logs()
    bridge_id = install_loguru_bridge(enqueue=True)
    try:
        response = TestClient(app).get("/enqueued/1")
    finally:
        remove_loguru_bridge(bridge_id)  # waits for Loguru's thread
    flush_logging()

    [line] = [payload for payload in collector.payloads if payload["message"] == "item.read"]
    assert line["request_id"] == response.headers["x-request-id"]
    assert line["trace_id"] == f"{1:032x}"
    assert line.get("user_context") == logged_user
    [record] = [record for record in collector.records if record.msg == "item.read"]
    assert record._obs_route == "/enqueued/{item_id}"  # what log volume is counted by
