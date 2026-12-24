from __future__ import annotations

import copy
import logging
import logging.handlers
import queue
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from ..config import LogQueueOverflowPolicy
from .circuit_breaker import _report_logging_failure

_LOGGER = logging.getLogger("fastapiobserver.logging")
_DROP_WARNING_INTERVAL_SECONDS = 60.0
# ponytail: caps the message text only. An object passed in `extra`, or as a
# non-str argument, is not measured and stays referenced until its record is written.
MAX_MESSAGE_CHARS = 32 * 1024


def cap_message(record: logging.LogRecord) -> logging.LogRecord:
    """*record*, or a copy with its message formatted and cut to ``MAX_MESSAGE_CHARS``.

    The size check reads only string lengths, so records that fit cost no formatting.
    """
    args = record.args or ()
    if isinstance(args, Mapping):
        args = tuple(args.values())
    size = len(record.msg) if isinstance(record.msg, str) else 0
    size += sum(len(arg) for arg in args if isinstance(arg, (str, bytes)))
    if size <= MAX_MESSAGE_CHARS:
        return record
    message = record.getMessage()
    if len(message) > MAX_MESSAGE_CHARS:
        # Leave room for the note, so a capped message fits on a second pass.
        keep = MAX_MESSAGE_CHARS - 40
        message = f"{message[:keep]}... [{len(message) - keep} characters cut]"
    record = copy.copy(record)
    record.msg = record.message = message
    record.args = None
    return record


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
        self._lock = threading.Lock()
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

    def handle(self, record: logging.LogRecord) -> None:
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
            super().handle(record)
            if time.monotonic() >= self._next_drop_warning:
                self._warn_of_drops()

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
            super().handle(warning)

    def flush(self, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        record = _FlushRecord()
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
        self._accepting = True

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        self.telemetry.record_drop_newest()
        _report_logging_failure("queue")

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # The stdlib version formats the record here and drops exc_info, which
        # loses the structured `error` field. The queue stays in-process, so keep
        # exc_info and leave formatting to the listener thread.
        record = cap_message(record)
        if not record.args and isinstance(record.msg, str):
            return record  # nothing to freeze, so no copy (about 1 us a line)
        record = copy.copy(record)
        record.message = record.getMessage()
        record.msg = record.message
        record.args = None
        return record

    def enqueue(self, record: logging.LogRecord) -> None:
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

            if self.overflow_policy == "drop_newest":
                self.telemetry.record_drop_newest()
                return

            if self.overflow_policy == "drop_oldest":
                self._drop_oldest_then_enqueue(record)
                return

            self._block_then_enqueue(record)
        finally:
            self.release()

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
        log_queue = cast(queue.Queue[logging.LogRecord], self.queue)
        try:
            log_queue.get_nowait()
            log_queue.task_done()  # dropped counts as done, or flush_logging() waits for it
            self.telemetry.record_drop_oldest()
        except queue.Empty:
            pass

        try:
            log_queue.put_nowait(record)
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
