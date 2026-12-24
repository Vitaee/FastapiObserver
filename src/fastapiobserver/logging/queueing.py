from __future__ import annotations

import copy
import logging
import logging.handlers
import queue
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import cast

from ..config import LogQueueOverflowPolicy
from ..utils import safe_str
from .circuit_breaker import _report_logging_failure
from .snapshot import MAX_MESSAGE_CHARS, PLAIN_TYPES, snapshot, snapshot_error

_LOGGER = logging.getLogger("fastapiobserver.logging")
_DROP_WARNING_INTERVAL_SECONDS = 60.0
# What StructuredJsonFormatter reads of `extra`.
_JSON_LINE_FIELDS = ("event", "user_context", "request_id", "trace_id", "span_id")
STANDARD_RECORD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}


def format_message(record: logging.LogRecord) -> str:
    """The record's message, or its unformatted text if the arguments don't fit it."""
    try:
        return record.getMessage()
    except Exception as error:
        return f"{safe_str(record.msg)} [arguments not formatted: {type(error).__name__}]"


def _cap(message: str) -> str:
    if len(message) <= MAX_MESSAGE_CHARS:
        return message
    keep = MAX_MESSAGE_CHARS - 40  # room for the note, so a cut message fits when it's held first
    return f"{message[:keep]}... [{len(message) - keep} characters cut]"


class ReentrantQueue(queue.Queue[logging.LogRecord]):
    """A queue that a thread can use while it is already inside one of its methods.

    Garbage collection and signal handlers interrupt a thread anywhere, and may log:
    asyncio does for a failed task that nobody awaited. With the plain lock of
    ``queue.Queue``, that thread would then wait for itself, and freeze the app.
    """

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize)
        self.mutex = threading.RLock()  # type: ignore[assignment]
        self.not_empty = threading.Condition(self.mutex)
        self.not_full = threading.Condition(self.mutex)
        self.all_tasks_done = threading.Condition(self.mutex)


@dataclass(frozen=True)
class LogQueueStatsSnapshot:
    queue_size: int
    queue_capacity: int
    overflow_policy: LogQueueOverflowPolicy
    enqueued_total: int
    dropped_total: int
    dropped_oldest_total: int
    dropped_newest_total: int
    blocked_total: int
    block_timeout_total: int

    def as_dict(self) -> dict[str, int | str]:
        return {
            "queue_size": self.queue_size,
            "queue_capacity": self.queue_capacity,
            "overflow_policy": self.overflow_policy,
            "enqueued_total": self.enqueued_total,
            "dropped_total": self.dropped_total,
            "dropped_oldest_total": self.dropped_oldest_total,
            "dropped_newest_total": self.dropped_newest_total,
            "blocked_total": self.blocked_total,
            "block_timeout_total": self.block_timeout_total,
        }


class LogQueueTelemetry:
    """Thread-safe in-memory counters for queue pressure visibility."""

    def __init__(self) -> None:
        self._lock = threading.RLock()  # reentrant for the same reason as ReentrantQueue
        self.reset(
            log_queue=None,
            queue_capacity=0,
            overflow_policy="drop_oldest",
        )

    def reset(
        self,
        *,
        log_queue: queue.Queue[logging.LogRecord] | None,
        queue_capacity: int,
        overflow_policy: LogQueueOverflowPolicy,
    ) -> None:
        with self._lock:
            self._queue = log_queue
            self._queue_capacity = queue_capacity
            self._overflow_policy = overflow_policy
            self._enqueued_total = 0
            self._dropped_total = 0
            self._dropped_oldest_total = 0
            self._dropped_newest_total = 0
            self._blocked_total = 0
            self._block_timeout_total = 0

    def record_enqueued(self) -> None:
        with self._lock:
            self._enqueued_total += 1

    def record_drop_oldest(self) -> None:
        with self._lock:
            self._dropped_total += 1
            self._dropped_oldest_total += 1

    def record_drop_newest(self) -> None:
        with self._lock:
            self._dropped_total += 1
            self._dropped_newest_total += 1

    @property
    def dropped_total(self) -> int:
        return self._dropped_total  # one int, so it needs no lock

    def record_blocked(self) -> None:
        with self._lock:
            self._blocked_total += 1

    def record_block_timeout(self) -> None:
        with self._lock:
            self._block_timeout_total += 1

    def snapshot(self) -> LogQueueStatsSnapshot:
        with self._lock:
            queue_ref = self._queue
            queue_capacity = self._queue_capacity
            overflow_policy = self._overflow_policy
            enqueued_total = self._enqueued_total
            dropped_total = self._dropped_total
            dropped_oldest_total = self._dropped_oldest_total
            dropped_newest_total = self._dropped_newest_total
            blocked_total = self._blocked_total
            block_timeout_total = self._block_timeout_total

        queue_size = _safe_queue_size(queue_ref)
        if queue_ref is not None:
            queue_capacity = queue_ref.maxsize

        return LogQueueStatsSnapshot(
            queue_size=queue_size,
            queue_capacity=queue_capacity,
            overflow_policy=overflow_policy,
            enqueued_total=enqueued_total,
            dropped_total=dropped_total,
            dropped_oldest_total=dropped_oldest_total,
            dropped_newest_total=dropped_newest_total,
            blocked_total=blocked_total,
            block_timeout_total=block_timeout_total,
        )


_LOG_QUEUE_TELEMETRY = LogQueueTelemetry()


class _FlushRecord(logging.LogRecord):
    def __init__(self) -> None:
        super().__init__(__name__, logging.NOTSET, "", 0, "", (), None)
        self.done = threading.Event()
        self.succeeded = True


def _drop_oldest(log_queue: queue.Queue[logging.LogRecord]) -> bool:
    """Remove the oldest log record, but not a marker that a flush or a stop waits for."""
    with log_queue.mutex:
        for index, record in enumerate(log_queue.queue):
            if record is not None and not isinstance(record, _FlushRecord):
                del log_queue.queue[index]
                break
        else:
            return False
    log_queue.task_done()  # dropped counts as done, or flush_logging() waits for it
    return True


class DrainingQueueListener(logging.handlers.QueueListener):
    """Serialize sink I/O, including flushes, with deadlines on callers' waits.

    Writes what *queue_handler* queued, and warns when that had to drop records.
    """

    _sentinel = None
    _thread: threading.Thread | None
    _sentinel_enqueued = False
    _reported_drops = 0
    _next_drop_warning = 0.0

    def __init__(
        self, queue_handler: OverflowPolicyQueueHandler, *outputs: logging.Handler
    ) -> None:
        super().__init__(queue_handler.queue, *outputs, respect_handler_level=True)
        self.queue_handler = queue_handler
        self._writing = threading.RLock()
        self.stuck_at_fork = False

    def start(self) -> None:
        super().start()
        self.queue_handler.writer = self._thread

    def write_directly(self) -> None:
        """Stop the thread, and write each later record on the thread that logs it."""
        self.stop()
        self.queue_handler.write = self.handle
        with suppress(queue.Empty):
            while True:  # what was queued after the thread's last record
                self.handle(self.dequeue(block=False))

    def pause_for_fork(self) -> None:
        """Wait until the current record is written, and keep the next ones waiting.

        A child gets the outputs as they are at the fork. In the middle of a write that
        includes the stream's lock, which nothing in the child would release, so the child
        could never write a line. An output that is stuck delays the fork by a second at
        most. The child then needs streams of its own.
        """
        self.stuck_at_fork = not self._writing.acquire(timeout=1.0)

    def resume_after_fork(self) -> None:
        with suppress(RuntimeError):  # pause_for_fork() gave up waiting
            self._writing.release()

    def handle(self, record: logging.LogRecord) -> None:
        with self._writing:
            self._handle(record)

    def _handle(self, record: logging.LogRecord) -> None:
        if isinstance(record, _FlushRecord):
            try:
                self._warn_of_drops()
                for handler in self.handlers:
                    try:
                        handler.flush()
                    except Exception:
                        record.succeeded = False
            finally:
                record.done.set()
        else:
            self._write(record)
            if time.monotonic() >= self._next_drop_warning:
                self._warn_of_drops()

    def _write(self, record: logging.LogRecord) -> None:
        for handler in self.handlers:
            if record.levelno >= handler.level:
                try:
                    handler.handle(record)
                except Exception:
                    # Without the circuit breaker, this would end the listener thread, and
                    # with it all logging.
                    _report_logging_failure(type(handler).__name__)

    def _warn_of_drops(self) -> None:
        """Write how many records were dropped since the last such warning.

        Straight to the outputs, after the filters that every record passes. In the
        full queue it would push out another record, or be dropped itself.
        """
        telemetry = self.queue_handler.telemetry
        dropped = telemetry.dropped_total - self._reported_drops
        if dropped <= 0 or not _LOGGER.isEnabledFor(logging.WARNING):
            return
        self._reported_drops += dropped
        self._next_drop_warning = time.monotonic() + _DROP_WARNING_INTERVAL_SECONDS
        stats = telemetry.snapshot()
        event = {
            "dropped": dropped,
            "queue_capacity": stats.queue_capacity,
            "overflow_policy": stats.overflow_policy,
        }
        warning = _LOGGER.makeRecord(
            _LOGGER.name, logging.WARNING, __file__, 0, "log_queue.dropped", (), None,
            extra={"event": event, "_skip_enrichers": True},
        )
        if self.queue_handler.filter(warning):
            self._write(warning)

    def flush(self, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        record = _FlushRecord()
        if self._thread is None:  # after write_directly()
            self.handle(record)
            return record.succeeded
        try:
            cast(queue.Queue[logging.LogRecord], self.queue).put(
                record, timeout=max(0.0, deadline - time.monotonic())
            )
        except queue.Full:
            return False
        return record.done.wait(max(0.0, deadline - time.monotonic())) and record.succeeded

    def stop(self, timeout_seconds: float = 5.0) -> None:
        thread = self._thread
        if thread is None:
            return
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while thread.is_alive() and not self._sentinel_enqueued:
            remaining = deadline - time.monotonic()
            try:
                cast(queue.Queue[logging.LogRecord | None], self.queue).put(
                    self._sentinel, timeout=max(0.0, min(0.05, remaining))
                )
                self._sentinel_enqueued = True
            except queue.Full:
                if remaining <= 0:
                    raise TimeoutError("Log listener did not drain before its deadline") from None
        thread.join(max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            raise TimeoutError("Log listener did not stop before its deadline")
        self._thread = None


class OverflowPolicyQueueHandler(logging.handlers.QueueHandler):
    """Queue handler with explicit overflow policy and queue telemetry."""

    def __init__(
        self,
        log_queue: queue.Queue[logging.LogRecord],
        *,
        overflow_policy: LogQueueOverflowPolicy,
        block_timeout_seconds: float,
        telemetry: LogQueueTelemetry,
    ) -> None:
        super().__init__(log_queue)
        self.overflow_policy = overflow_policy
        self.block_timeout_seconds = block_timeout_seconds
        self.telemetry = telemetry
        self.writer: threading.Thread | None = None
        self.write: Callable[[logging.LogRecord], None] | None = None  # without the queue
        # Whether an output reads more of a record than this library's JSON lines hold.
        self.keep_everything = True
        self._accepting = True

    def handle(self, record: logging.LogRecord) -> bool | logging.LogRecord:  # type: ignore[override]
        # The base class holds the handler's lock while it queues the record. A thread that
        # waits for room under the "block" policy would then hold up every other one, and
        # their timeouts would add up.
        passed = self.filter(record)
        if passed:
            self.emit(passed if isinstance(passed, logging.LogRecord) else record)
        return passed

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        self.telemetry.record_drop_newest()
        _report_logging_failure("queue")

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # The stdlib version formats the record here, which loses the fields. This leaves
        # formatting to the listener thread, with nothing on the record that the
        # application could change meanwhile, or that would use its database session there.
        message = _cap(format_message(record))
        objects = [
            name
            for name, value in record.__dict__.items()
            if type(value) not in PLAIN_TYPES
            and name not in STANDARD_RECORD_ATTRS
            and not name.startswith("_")  # this library's own
        ]
        if message is record.msg and not objects and not record.exc_info:
            return record  # nothing to freeze, so no copy (about 1 us a line)
        record = copy.copy(record)  # other handlers still get the original
        record.__dict__.update(message=message, msg=message, args=None)
        for name in objects:
            value = record.__dict__.pop(name)
            if self.keep_everything or name in _JSON_LINE_FIELDS:
                record.__dict__[name] = snapshot(value)
        if record.exc_info:
            record._error = snapshot_error(record.exc_info)
            if not self.keep_everything:
                record.exc_info = None
        return record

    def enqueue(self, record: logging.LogRecord) -> None:
        if self.write is not None:
            self.write(record)
            return
        self.acquire()
        try:
            # Also protects direct emit() calls for a request's held records.
            if not self._accepting:
                return
            try:
                self.queue.put_nowait(record)
                self.telemetry.record_enqueued()
                return
            except queue.Full:
                pass

            # The thread that empties the queue would wait for itself.
            if self.overflow_policy == "drop_newest" or threading.current_thread() is self.writer:
                self.telemetry.record_drop_newest()
                return

            if self.overflow_policy == "drop_oldest":
                self._drop_oldest_then_enqueue(record)
                return
        finally:
            self.release()
        self._block_then_enqueue(record)

    def stop_accepting(self) -> None:
        """Refuse records from now on; this library's teardown calls it before
        stopping the listener.

        ``close()`` must not do this. ``logging.config.dictConfig()`` and
        ``fileConfig()`` close every existing handler and leave it attached, as
        ``uvicorn.run(app)`` does after the application was imported, and each
        later record would be lost while the listener still runs.
        """
        self.acquire()
        try:
            self._accepting = False
        finally:
            self.release()

    def _drop_oldest_then_enqueue(self, record: logging.LogRecord) -> None:
        if _drop_oldest(cast(queue.Queue[logging.LogRecord], self.queue)):
            self.telemetry.record_drop_oldest()
        try:
            self.queue.put_nowait(record)
            self.telemetry.record_enqueued()
        except queue.Full:
            # Another producer can win the free slot; newest record is dropped.
            self.telemetry.record_drop_newest()

    def _block_then_enqueue(self, record: logging.LogRecord) -> None:
        log_queue = cast(queue.Queue[logging.LogRecord], self.queue)
        self.telemetry.record_blocked()
        try:
            log_queue.put(
                record,
                block=True,
                timeout=self.block_timeout_seconds,
            )
            self.telemetry.record_enqueued()
        except queue.Full:
            self.telemetry.record_block_timeout()
            self.telemetry.record_drop_newest()


def get_log_queue_stats() -> dict[str, int | str]:
    """Return a snapshot of queue pressure counters for diagnostics/metrics."""
    return _LOG_QUEUE_TELEMETRY.snapshot().as_dict()


def _safe_queue_size(log_queue: queue.Queue[logging.LogRecord] | None) -> int:
    if log_queue is None:
        return 0
    try:
        return log_queue.qsize()
    except Exception:
        return 0
