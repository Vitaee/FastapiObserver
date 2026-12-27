"""The library's own metrics, which Prometheus and OpenTelemetry both export.

Each is reported as it happens, before any log rate limit: a warning is written at
most once a minute or once per statement, and its counter sees every occurrence.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple


class Metric(NamedTuple):
    description: str
    labels: tuple[str, ...] = ()
    is_gauge: bool = False  # goes down too, which a counter can't


# In OpenTelemetry a metric is called fastapiobserver.<name>. On /metrics it has
# underscores for the dots, and a counter ends in _total. That is also what Prometheus
# makes of the first one by default, so queries and alerts match either.
LIBRARY_METRICS: dict[str, Metric] = {
    # Diagnostics: problems that the library noticed.
    "db.n_plus_one": Metric(
        "Requests in which one SQL statement ran 10 or more times, by route.",
        ("route",),
    ),
    "db.slow_query": Metric(
        "Requests in which one SQL statement reached the slow-query threshold, by route.",
        ("route",),
    ),
    "http.n_plus_one": Metric(
        "Requests in which one outbound HTTP target was called 10 or more times, by route.",
        ("route",),
    ),
    "http.validation_errors": Metric(
        "Request validation errors (HTTP 422), by route and field.",
        ("route", "field"),
    ),
    "db.connection_held_during_http": Metric(
        "Requests that made an outbound HTTP call while holding a SQLAlchemy connection, by route.",
        ("route",),
    ),
    "db.connection_held_idle": Metric(
        "Requests that held a SQLAlchemy connection 100 ms or longer beyond their queries' time, "
        "by route.",
        ("route",),
    ),
    "db.pool_exhausted": Metric(
        "Requests that started or ended while a SQLAlchemy pool had no free connection.",
        ("engine",),
    ),
    "threadpool.saturated": Metric(
        "Requests that started or ended while every thread was busy and calls were waiting."
    ),
    "gc.pause": Metric("Requests that garbage collection paused for 100 ms or longer in total."),
    "event_loop.blocked": Metric(
        "Times the event loop was blocked for longer than the threshold."
    ),
    # WebSocket traffic.
    "websocket.active_sessions": Metric(
        "WebSocket sessions that were accepted and haven't ended, by route.",
        ("route",),
        is_gauge=True,
    ),
    "websocket.sessions": Metric(
        "WebSocket sessions that ended, by route and outcome (closed, rejected or failed).",
        ("route", "outcome"),
    ),
    "websocket.messages": Metric(
        "WebSocket messages, by route and direction (received or sent).",
        ("route", "direction"),
    ),
}

# Called with the metric's name, its label values and how much to add, on the thread
# that reported it.
Listener = Callable[[str, tuple[str, ...], int], None]
_listeners: list[Listener] = []


def add_listener(listener: Listener) -> None:
    """Call *listener* for each report from now on. Adding it twice is the same as once."""
    if listener not in _listeners:
        _listeners.append(listener)


def report_metric(name: str, *labels: str, count: int = 1) -> None:
    for listener in _listeners:
        try:
            listener(name, labels, count)
        except Exception:
            # Counting something must never fail the request it happened in.
            pass


__all__ = ["LIBRARY_METRICS", "Metric", "add_listener", "report_metric"]
