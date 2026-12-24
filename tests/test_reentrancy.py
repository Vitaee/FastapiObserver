"""Garbage collection and signal handlers interrupt a thread anywhere, and end up in this library.

A session that was never closed returns its connection, and asyncio logs a failed task that
nobody awaited. A thread that holds one of the library's locks then must not wait for itself.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import pytest

from fastapiobserver import request_context
from fastapiobserver.logging import (
    flush_logging,
    get_log_queue_stats,
    setup as logging_setup,
    state,
    volume,
)
from fastapiobserver.logging.queueing import _LOG_QUEUE_TELEMETRY
from fastapiobserver.request_context import RequestState
from tests.helpers import capture_logs


def _log() -> None:
    logging.getLogger("tests").info("from a finalizer")


def _return_connection() -> None:
    RequestState({}).on_db_checkin(0.1)


def _write_without_the_queue() -> None:
    record = logging.makeLogRecord({"msg": "x", "_obs_route": "/orders"})
    volume.count_log_bytes(record, "{}")


LOCKS: list[tuple[str, Callable[[], Any], Callable[[], None]]] = [
    ("queue", lambda: state._QUEUE_LISTENER.queue.mutex, _log),  # type: ignore[union-attr]
    ("queue counters", lambda: state._QUEUE_LISTENER.queue_handler.telemetry._lock, _log),  # type: ignore[union-attr]
    ("request calls", lambda: request_context._CALLS_LOCK, _return_connection),
    ("log volume", lambda: volume._LOCK, _write_without_the_queue),
]


@pytest.mark.parametrize("forked", [False, True], ids=["", "in a forked worker"])
@pytest.mark.parametrize(
    ("lock", "interrupt"), [case[1:] for case in LOCKS], ids=[case[0] for case in LOCKS]
)
def test_a_thread_interrupted_while_it_holds_a_lock_does_not_freeze(
    lock: Callable[[], Any],
    interrupt: Callable[[], None],
    forked: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collector = capture_logs()
    if forked:  # what a worker runs after the fork, which replaces the locks
        # Keep the new ones out of the other cases, which check the ones the modules start with.
        monkeypatch.setattr(request_context, "_CALLS_LOCK", None)
        monkeypatch.setattr(volume, "_LOCK", None)
        monkeypatch.setattr(_LOG_QUEUE_TELEMETRY, "_lock", None)
        logging_setup._restart_queue_listener_in_child()

    held = lock()
    with held:
        assert held.acquire(blocking=False), "this thread would wait for itself"
        held.release()
        interrupt()

    if interrupt is _log:
        assert flush_logging()
        assert get_log_queue_stats()["enqueued_total"] == 1
        assert collector.payloads[-1]["message"] == "from a finalizer"
