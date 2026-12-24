"""The library's metrics that are read, instead of reported as something happens.

They describe this process: its log queue and outputs, its thread pool and its database
pools. Prometheus and OpenTelemetry export them like those in ``library_metrics``, which
explains the names.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import get_args

from .library_metrics import Metric
from .logging import (
    CircuitBreakerState,
    get_log_bytes_by_route,
    get_log_queue_stats,
    get_sink_circuit_breaker_stats,
)
from .pools import db_pool_usage, thread_pool_usage

POLLED_METRICS: dict[str, Metric] = {
    "log_queue.size": Metric(
        "Current number of log records waiting in the core queue.", is_gauge=True
    ),
    "log_queue.capacity": Metric("Configured capacity of the core logging queue.", is_gauge=True),
    "log_queue.overflow_policy_info": Metric(
        "Current overflow policy for the core logging queue.", ("policy",), is_gauge=True
    ),
    "log_queue.enqueued": Metric("Total log records accepted into the core queue."),
    "log_queue.dropped": Metric("Total log records dropped due to queue pressure.", ("reason",)),
    "log_queue.blocked": Metric(
        "Total times producers entered blocking mode while queue was full."
    ),
    "log_queue.block_timeouts": Metric(
        "Total blocking enqueue attempts that timed out and dropped the newest record."
    ),
    "log.bytes": Metric(
        "Bytes of JSON log lines written, by the route of the request that wrote them.",
        ("route",),
    ),
    "sink_circuit_breaker.state_info": Metric(
        "Current sink circuit-breaker state.", ("sink", "state"), is_gauge=True
    ),
    "sink_circuit_breaker.failures": Metric(
        "Total sink handler failures observed by circuit breakers.", ("sink",)
    ),
    "sink_circuit_breaker.skipped": Metric(
        "Total records skipped while sink circuit breaker was open.", ("sink",)
    ),
    "sink_circuit_breaker.opens": Metric(
        "Total transitions into open state for sink circuit breakers.", ("sink",)
    ),
    "sink_circuit_breaker.half_open": Metric(
        "Total transitions into half-open state for sink circuit breakers.", ("sink",)
    ),
    "sink_circuit_breaker.closes": Metric(
        "Total transitions back to closed state for sink circuit breakers.", ("sink",)
    ),
    "threadpool.busy": Metric("Threads running sync endpoints and dependencies.", is_gauge=True),
    "threadpool.limit": Metric("Threads AnyIO's default pool may run at once.", is_gauge=True),
    "threadpool.waiting": Metric("Calls waiting for a thread.", is_gauge=True),
    "db.pool_checked_out": Metric(
        "Connections checked out of each SQLAlchemy pool.", ("engine",), is_gauge=True
    ),
    "db.pool_limit": Metric(
        "Connections each SQLAlchemy pool may hand out: pool_size plus max_overflow.",
        ("engine",),
        is_gauge=True,
    ),
}


def read_polled_metrics() -> Iterator[tuple[str, tuple[str, ...], float]]:
    """The values right now, each with its metric's name and the values of its labels."""
    queue = get_log_queue_stats()
    yield "log_queue.size", (), float(queue["queue_size"])
    yield "log_queue.capacity", (), float(queue["queue_capacity"])
    yield "log_queue.overflow_policy_info", (str(queue["overflow_policy"]),), 1
    yield "log_queue.enqueued", (), float(queue["enqueued_total"])
    yield "log_queue.dropped", ("drop_oldest",), float(queue["dropped_oldest_total"])
    yield "log_queue.dropped", ("drop_newest",), float(queue["dropped_newest_total"])
    yield "log_queue.blocked", (), float(queue["blocked_total"])
    yield "log_queue.block_timeouts", (), float(queue["block_timeout_total"])

    for route, size in sorted(get_log_bytes_by_route().items()):
        yield "log.bytes", (route,), size

    for sink, stats in sorted(get_sink_circuit_breaker_stats().items()):
        # Every state, so that one which has ended reads 0 instead of keeping its last value.
        for state in get_args(CircuitBreakerState):
            yield "sink_circuit_breaker.state_info", (sink, state), int(state == stats["state"])
        for event in ("failures", "skipped", "opens", "half_open", "closes"):
            yield f"sink_circuit_breaker.{event}", (sink,), float(stats[f"{event}_total"])

    threads = thread_pool_usage()
    if threads is not None:
        busy, limit, waiting = threads
        yield "threadpool.busy", (), busy
        yield "threadpool.limit", (), limit
        yield "threadpool.waiting", (), waiting

    # Engines with the same URL share a label, so they are one series.
    pools: dict[str, tuple[int, float]] = {}
    for engine, checked_out, limit in db_pool_usage():
        others_checked_out, others_limit = pools.get(engine, (0, 0))
        pools[engine] = (others_checked_out + checked_out, others_limit + limit)
    for engine, (checked_out, limit) in pools.items():
        yield "db.pool_checked_out", (engine,), checked_out
        yield "db.pool_limit", (engine,), limit


__all__ = ["POLLED_METRICS", "read_polled_metrics"]
