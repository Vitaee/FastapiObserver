from __future__ import annotations

import logging
import queue
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fastapiobserver import ObservabilitySettings, install_observability
from fastapiobserver.logging import (
    LogQueueTelemetry,
    OverflowPolicyQueueHandler,
    flush_logging,
    setup_logging,
    state,
)
from fastapiobserver.logging.queueing import format_message
from tests.helpers import Collector, capture_logs


@pytest.mark.parametrize(
    ("policy", "kept", "counts"),
    [
        ("drop_newest", "first", {"enqueued_total": 1, "dropped_newest_total": 1}),
        ("drop_oldest", "second", {"enqueued_total": 2, "dropped_oldest_total": 1}),
        (
            "block",
            "first",
            {"enqueued_total": 1, "dropped_newest_total": 1, "blocked_total": 1,
             "block_timeout_total": 1},
        ),
    ],
)
def test_overflow_policy_decides_which_record_a_full_queue_keeps(
    policy: str, kept: str, counts: dict[str, int]
) -> None:
    telemetry = LogQueueTelemetry()
    log_queue: queue.Queue[logging.LogRecord] = queue.Queue(maxsize=1)
    telemetry.reset(log_queue=log_queue, queue_capacity=1, overflow_policy=policy)
    handler = OverflowPolicyQueueHandler(
        log_queue, overflow_policy=policy, block_timeout_seconds=0.01, telemetry=telemetry,
    )

    handler.enqueue(logging.makeLogRecord({"msg": "first"}))
    handler.enqueue(logging.makeLogRecord({"msg": "second"}))

    assert log_queue.get_nowait().msg == kept
    snapshot = telemetry.snapshot()
    assert snapshot.dropped_total == 1
    for name in (
        "enqueued_total", "dropped_oldest_total", "dropped_newest_total", "blocked_total",
    ):
        assert getattr(snapshot, name) == counts.get(name, 0), name
    if "block_timeout_total" in counts:
        assert snapshot.block_timeout_total == counts["block_timeout_total"]


def test_dropped_records_are_reported_once_a_minute_and_when_logs_are_flushed() -> None:
    collector = capture_logs()
    listener = state._QUEUE_LISTENER
    assert listener is not None

    def reported() -> list[int]:
        return [
            line["event"]["dropped"]
            for line in collector.payloads
            if line["message"] == "log_queue.dropped"
        ]

    def drop(records: int) -> None:
        for _ in range(records):
            listener.queue_handler.telemetry.record_drop_oldest()
        logging.getLogger("tests").info("the next line that is written")
        listener.queue.join()

    drop(3)
    assert reported() == [3]
    assert collector.payloads[-1]["event"] == {
        "dropped": 3, "queue_capacity": 10_000, "overflow_policy": "drop_oldest",
    }
    drop(2)
    assert reported() == [3]
    listener._next_drop_warning = 0.0  # a minute later
    drop(1)
    assert reported() == [3, 3]
    drop(4)
    flush_logging()  # as when the app stops
    flush_logging()
    assert reported() == [3, 3, 4]


@pytest.mark.parametrize("level_on_error", [None, "DEBUG"])
def test_dropped_records_are_not_reported_below_the_log_level(level_on_error: str | None) -> None:
    collector = capture_logs(
        ObservabilitySettings(log_level="ERROR", log_level_on_error=level_on_error)
    )
    listener = state._QUEUE_LISTENER
    assert listener is not None

    listener.queue_handler.telemetry.record_drop_oldest()
    flush_logging()

    assert collector.records == []


def test_prepare_freezes_arguments_and_passes_other_records_through() -> None:
    handler = OverflowPolicyQueueHandler(
        queue.Queue(),
        overflow_policy="drop_oldest",
        block_timeout_seconds=1.0,
        telemetry=LogQueueTelemetry(),
    )
    plain = logging.makeLogRecord({"msg": "request.completed"})
    items = ["a"]
    with_args = logging.makeLogRecord({"msg": "items %s"})
    with_args.args = (items,)

    assert handler.prepare(plain) is plain  # nothing to freeze, so not copied
    prepared = handler.prepare(with_args)
    items.append("b")  # changed after the call, before the listener formats it
    assert prepared is not with_args
    assert (prepared.getMessage(), prepared.args) == ("items ['a']", None)


def test_lines_hold_the_values_that_an_event_had_when_it_was_logged() -> None:
    collector = capture_logs()
    step: dict[str, object] = {"number": 1, "items": [{"id": "a"}]}
    step["self"] = step  # a loop, which must not be followed forever

    listener = state._QUEUE_LISTENER
    assert listener is not None
    listener.pause_for_fork()  # the listener falls behind
    logging.getLogger("tests").info("step", extra={"event": step})
    step["number"] = 2
    step["items"][0]["id"] = "b"  # type: ignore[index]
    listener.resume_after_fork()
    assert flush_logging()

    event = collector.payloads[0]["event"]
    assert (event["number"], event["items"]) == (1, [{"id": "a"}])


def test_held_lines_hold_the_values_that_they_were_logged_with() -> None:
    app = FastAPI()
    collector = Collector()

    @app.get("/checkout")
    def checkout() -> None:
        cart = ["book"]
        event = {"step": 1}
        logging.getLogger("tests").debug("cart %s", cart, extra={"event": event})
        cart.clear()
        event["step"] = 2
        raise RuntimeError("payment failed")

    settings = ObservabilitySettings(log_level_on_error="DEBUG")
    install_observability(app, settings)
    setup_logging(settings, logs_mode="otlp", extra_handlers=[collector])
    TestClient(app, raise_server_exceptions=False).get("/checkout")
    assert flush_logging()

    [line] = [line for line in collector.payloads if line["logger"] == "tests"]
    assert (line["message"], line["event"]) == ("cart ['book']", {"step": 1})


def test_a_failing_output_does_not_end_logging_without_the_circuit_breaker(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class BrokenSink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise ConnectionError("S3CRET")

    collector = Collector()
    setup_logging(
        ObservabilitySettings(sink_circuit_breaker_enabled=False),
        logs_mode="otlp",
        extra_handlers=[BrokenSink(), collector],
    )
    logging.getLogger("tests").info("first")
    logging.getLogger("tests").info("second")

    assert flush_logging()
    assert [line["message"] for line in collector.payloads] == ["first", "second"]
    errors = capsys.readouterr().err
    assert "BrokenSink" in errors and "S3CRET" not in errors


def test_a_full_queue_drops_records_but_not_the_marker_that_a_flush_waits_for() -> None:
    capture_logs(ObservabilitySettings(log_queue_max_size=2))
    listener = state._QUEUE_LISTENER
    assert listener is not None
    flushed: list[bool] = []

    listener.pause_for_fork()  # the listener falls behind
    logging.getLogger("tests").info("taken by the listener")
    while listener.queue.qsize():  # type: ignore[attr-defined]
        time.sleep(0.001)
    flush = threading.Thread(target=lambda: flushed.append(flush_logging(5)))
    flush.start()
    while not listener.queue.qsize():  # type: ignore[attr-defined]
        time.sleep(0.001)
    for number in range(5):
        logging.getLogger("tests").info("line %d", number)
    listener.resume_after_fork()
    flush.join()

    assert flushed == [True]


def test_threads_that_wait_for_room_in_the_queue_wait_side_by_side() -> None:
    handler = OverflowPolicyQueueHandler(
        queue.Queue(maxsize=1),
        overflow_policy="block",
        block_timeout_seconds=0.3,
        telemetry=LogQueueTelemetry(),
    )
    record = logging.makeLogRecord({"msg": "line"})
    handler.handle(record)

    threads = [threading.Thread(target=handler.handle, args=(record,)) for _ in range(8)]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert time.monotonic() - started < 1.2  # one after the other, it takes 2.4 s


def test_a_message_that_does_not_fit_its_arguments_is_still_logged() -> None:
    record = logging.LogRecord("tests", logging.INFO, __file__, 1, "paid %s of %s", ("1",), None)
    assert format_message(record) == "paid %s of %s [arguments not formatted: TypeError]"


@pytest.mark.parametrize(
    ("msg", "arg", "message_end"),
    [
        ("%(body)s", {"body": "x" * 40_000}, " characters cut]"),  # mapping argument
        ("%.5s", "x" * 40_000, "xxxxx"),  # long argument, short message: frozen, not cut
    ],
)
def test_cap_message_measures_arguments_and_formats_only_long_ones(
    msg: str, arg: object, message_end: str
) -> None:
    from fastapiobserver.logging.queueing import MAX_MESSAGE_CHARS, cap_message

    record = logging.LogRecord("tests", logging.INFO, __file__, 1, msg, (arg,), None)
    capped = cap_message(record)

    assert capped is not record and capped.args is None
    assert capped.getMessage().endswith(message_end)
    assert len(capped.getMessage()) <= MAX_MESSAGE_CHARS
    assert cap_message(capped) is capped
