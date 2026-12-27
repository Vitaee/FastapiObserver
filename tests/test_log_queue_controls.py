from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import Counter, defaultdict
from typing import Any
from uuid import UUID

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


def _queue_handler() -> OverflowPolicyQueueHandler:
    return OverflowPolicyQueueHandler(
        queue.Queue(),
        overflow_policy="drop_oldest",
        block_timeout_seconds=1.0,
        telemetry=LogQueueTelemetry(),
    )


def test_prepare_freezes_arguments_and_passes_other_records_through() -> None:
    handler = _queue_handler()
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
    counts = Counter(step=1)
    by_user = defaultdict(list, ada=["a"])
    others = {"counts": counts, "by_user": by_user, "tags": {"a"}, "pair": ([1],)}
    step["others"] = others

    listener = state._QUEUE_LISTENER
    assert listener is not None
    listener.pause_for_fork()  # the listener falls behind
    logging.getLogger("tests").info("step", extra={"event": step})
    step["number"] = 2
    step["items"][0]["id"] = "b"  # type: ignore[index]
    counts["later"] += 1
    by_user["ada"].append("b")
    others["tags"].add("b")
    others["pair"][0].append(2)
    listener.resume_after_fork()
    assert flush_logging()

    event = collector.payloads[0]["event"]
    assert (event["number"], event["items"]) == (1, [{"id": "a"}])
    assert event["others"] == {
        "counts": {"step": 1}, "by_user": {"ada": ["a"]}, "tags": ["a"], "pair": [[1]],
    }


def test_objects_that_all_refer_to_each_other_are_copied_once() -> None:
    nodes: list[dict[str, Any]] = [{"id": number} for number in range(20)]
    for node in nodes:
        node["links"] = nodes
    record = logging.makeLogRecord({"msg": "linked", "event": {"nodes": nodes}})

    event = _queue_handler().prepare(record).event  # type: ignore[attr-defined]

    first = event["nodes"][0]
    assert first is not nodes[0]
    assert event["nodes"] is first["links"] and first["id"] == 0


def test_an_event_of_too_many_objects_is_cut_when_it_is_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("fastapiobserver.logging.snapshot.MAX_SANITIZE_CONTAINERS", 10)
    record = logging.makeLogRecord({"msg": "import", "event": {"rows": [[n] for n in range(20)]}})

    rows = _queue_handler().prepare(record).event["rows"]  # type: ignore[attr-defined]

    assert rows[:8] == [[n] for n in range(8)]
    assert set(rows[8:]) == {"<too large to log>"}


def test_only_what_an_output_reads_is_kept_from_a_record(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Session:
        def __str__(self) -> str:
            shown.append("session")
            return "a session"

    shown: list[str] = []
    extra = {"session": Session(), "request_id": UUID(int=1), "event": {"id": UUID(int=2)}}
    try:
        raise ValueError("no such order")
    except ValueError as exc:
        error = (ValueError, exc, exc.__traceback__)
        record = logging.makeLogRecord(
            {"msg": "failed", "levelno": logging.ERROR, "exc_info": error, **extra}
        )

    setup_logging(ObservabilitySettings())
    logging.getLogger().handle(record)
    assert flush_logging()

    line = json.loads(capsys.readouterr().out)
    assert shown == []
    assert (line["request_id"], line["event"]) == (str(UUID(int=1)), {"id": str(UUID(int=2))})
    assert (line["error"]["type"], line["error"]["message"]) == ("ValueError", "no such order")
    assert "raise ValueError" in line["error"]["stacktrace"]
    listener = state._QUEUE_LISTENER
    assert listener is not None
    queued = listener.queue_handler.prepare(record)
    assert queued.exc_info is None and not hasattr(queued, "session")

    collector = capture_logs()  # an output of the application's own can read everything
    logging.getLogger().handle(record)
    assert flush_logging()
    [queued] = collector.records
    assert queued.exc_info is record.exc_info
    assert queued.session == "a session"  # type: ignore[attr-defined]


def test_lines_logged_while_the_log_thread_stops_are_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collector = capture_logs()
    listener = state._QUEUE_LISTENER
    assert listener is not None
    stop = listener.stop

    def stop_then_log() -> None:
        stop()
        logging.getLogger("tests").info("just too late")

    monkeypatch.setattr(listener, "stop", stop_then_log)
    listener.write_directly()

    assert [line["message"] for line in collector.payloads] == ["just too late"]


def test_other_handlers_get_what_the_application_passed() -> None:
    order = {"id": UUID(int=1)}
    record = logging.makeLogRecord({"msg": "paid %s", "args": (order,), "event": order})

    prepared = _queue_handler().prepare(record)

    assert prepared.event == {"id": str(UUID(int=1))}  # type: ignore[attr-defined]
    assert record.event is order  # type: ignore[attr-defined]
    assert record.args == (order,)


def test_a_line_logged_close_to_the_recursion_limit_is_still_written() -> None:
    collector = capture_logs()

    def recurse() -> None:
        try:
            recurse()
        except RecursionError:
            logging.getLogger("tests").warning("too deep", extra={"event": {"items": [[1]]}})
            raise

    with pytest.raises(RecursionError):
        recurse()
    assert flush_logging()
    # A line that found no stack left in the queue handler is dropped, and reported as such.
    messages = {line["message"] for line in collector.payloads}
    assert messages - {"log_queue.dropped"} == {"too deep"}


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


def test_the_log_thread_never_waits_for_itself() -> None:
    collector = capture_logs(ObservabilitySettings(
        log_queue_max_size=2, log_queue_overflow_policy="block", log_queue_block_timeout_seconds=8,
    ))
    log = logging.getLogger("tests")
    full = threading.Event()

    class LoggingFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            if record.getMessage() == "first":
                full.wait(30)
                log.warning("from the log thread")
            return True

    collector.addFilter(LoggingFilter())
    log.info("first")
    listener = state._QUEUE_LISTENER
    assert listener is not None
    while listener.queue.qsize():  # type: ignore[attr-defined]
        time.sleep(0.001)
    log.info("second")
    log.info("third")
    full.set()

    assert flush_logging(4)
    messages = [line["message"] for line in collector.payloads]
    assert messages == ["first", "log_queue.dropped", "second", "third"]


def test_a_message_that_does_not_fit_its_arguments_is_still_logged() -> None:
    record = logging.LogRecord("tests", logging.INFO, __file__, 1, "paid %s of %s", ("1",), None)
    assert format_message(record) == "paid %s of %s [arguments not formatted: TypeError]"


@pytest.mark.parametrize(
    ("msg", "arg", "message_end"),
    [
        ("%(body)s", {"body": "x" * 40_000}, " characters cut]"),  # mapping argument
        ("%s", ["x"] * 40_000, " characters cut]"),
        ("%.5s", "x" * 40_000, "xxxxx"),  # long argument, short message: frozen, not cut
    ],
)
def test_a_long_message_is_cut_before_it_is_queued(
    msg: str, arg: object, message_end: str
) -> None:
    from fastapiobserver.logging.queueing import MAX_MESSAGE_CHARS

    handler = _queue_handler()
    record = logging.LogRecord("tests", logging.INFO, __file__, 1, msg, (arg,), None)
    capped = handler.prepare(record)

    assert capped is not record and capped.args is None
    assert capped.getMessage().endswith(message_end)
    assert len(capped.getMessage()) <= MAX_MESSAGE_CHARS
    assert handler.prepare(capped) is capped
