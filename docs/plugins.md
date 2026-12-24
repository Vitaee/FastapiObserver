# Plugin Hooks

Extend behavior without editing package internals:

```python
import logging

from fastapiobserver import (
    register_log_enricher,
    register_log_filter,
    register_metric_hook,
)


def add_git_sha(payload: dict) -> dict:
    payload["git_sha"] = "abc123"
    return payload


def drop_uptime_monitor(record) -> bool:
    # Every request logs the same message. What tells them apart is in the event.
    event = getattr(record, "event", None)
    is_monitor = isinstance(event, dict) and event.get("client_ip") == "203.0.113.7"
    return not is_monitor or record.levelno >= logging.WARNING  # keep failed checks


def track_slow_requests(request, response, duration):
    if duration > 1.0:
        print(f"slow request: {request.url.path} {duration:.2f}s")


register_log_enricher("git_sha", add_git_sha)
register_log_filter("drop_uptime_monitor", drop_uptime_monitor)
register_metric_hook("slow_requests", track_slow_requests)
```

Plugin failures are isolated and do not crash request handling.

To leave out requests by path, such as health checks, you don't need a filter: set
[`OBS_LOG_EXCLUDE_PATHS`](logging.md#leaving-out-health-checks).

### Custom Metrics Backend Registry

Use `register_metrics_backend()` to plug in non-Prometheus backends without
modifying core code:

```python
from fastapiobserver.metrics import register_metrics_backend


class MyBackend:
    def observe(self, method, path, status_code, duration_seconds):
        ...

    def mount_endpoint(self, app, *, path="/metrics", metrics_format="negotiate"):
        # Optional: mount a backend-specific endpoint
        ...


def build_my_backend(*, service: str, environment: str, exemplars_enabled: bool):
    return MyBackend()


register_metrics_backend("my_backend", build_my_backend)
```

With `OBS_METRICS_LATENCY_BUCKETS_SECONDS` set, the factory also gets
`latency_buckets_seconds`, a tuple of numbers.

A custom backend gets HTTP requests only. The diagnostic counters and WebSocket metrics
go to Prometheus and OTLP.

### Formatter callables

`StructuredJsonFormatter` takes `enrich_event` and `sanitize_payload` callables.
See [keep your own sanitizer](security.md#keep-your-own-sanitizer).
