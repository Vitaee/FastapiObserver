"""Prometheus backend, ``/metrics`` endpoint and multiprocess helpers.

``prometheus_client`` is an optional dependency, so it is imported lazily.
"""

from __future__ import annotations

import gzip
import logging
import os
import re
import sys
import threading
from contextlib import contextmanager, suppress
from glob import glob
from typing import Any, Awaitable, Callable, Iterable, Iterator

from fastapi import FastAPI
from anyio import CapacityLimiter, to_thread
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from ..config import MetricsFormat
from ..library_metrics import LIBRARY_METRICS, Metric, add_listener
from ..logging.volume import start_counting
from ..polled_metrics import POLLED_METRICS, read_polled_metrics
from ..utils import normalize_path

_LOGGER = logging.getLogger("fastapiobserver.metrics")
_HTTP_LABELS = ("service", "environment", "method", "path", "status_code")
_DEFAULT_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.3, 0.5, 1, 3, 5, 10)
# Accept header pinned for the non-negotiating formats; prometheus_client picks the encoder.
_FORCED_ACCEPT = {
    "openmetrics": "application/openmetrics-text",
    "prometheus": "text/plain",
}
# The files that prometheus_client writes for the gauges of a live process, by its ID.
_LIVE_GAUGES_FILE = re.compile(r"gauge_live\w*_(\d+)\.db")
# In multiprocess mode, how old a worker's polled metrics can be. Prometheus rarely
# scrapes more often than this.
_COPY_INTERVAL_SECONDS = 5.0


def _import_prometheus_client() -> Any:
    if not _multiprocess_dir() and "prometheus_client" not in sys.modules:
        # It takes a blank variable for the working directory, and writes files there.
        os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
    try:
        import prometheus_client
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Prometheus support requires `pip install fastapi-observer[prometheus]`"
        ) from exc
    return prometheus_client


def _multiprocess_dir() -> str:
    return os.getenv("PROMETHEUS_MULTIPROC_DIR", "").strip()


def _validate_multiprocess_dir() -> None:
    path = _multiprocess_dir()
    if path and not (os.path.isdir(path) and os.access(path, os.W_OK)):
        raise RuntimeError(
            f"PROMETHEUS_MULTIPROC_DIR={path!r} must be an existing, writable directory. "
            "Create it before starting workers."
        )


def mark_prometheus_process_dead(pid: int) -> None:
    """Drop a dead worker's gauges in multiprocess mode.

    ``/metrics`` does that by itself, except on Windows.
    """
    if not _multiprocess_dir():
        return
    _import_prometheus_client()
    from prometheus_client import multiprocess

    with suppress(FileNotFoundError):  # a scrape was faster
        multiprocess.mark_process_dead(pid)


def _forget_dead_workers() -> None:
    """Drop the gauges of workers that no longer run, or every sum would include them.

    Gunicorn's ``child_exit`` hook can do that. Uvicorn's ``--workers`` has no hook.
    """
    files = glob(os.path.join(_multiprocess_dir(), "gauge_live*.db"))
    matches = (_LIVE_GAUGES_FILE.fullmatch(os.path.basename(file)) for file in files)
    pids = {int(match[1]) for match in matches if match}
    # prometheus_client can name the files after something else, such as a worker's
    # number. This process has a file too, so its own ID shows what the numbers are.
    if os.getpid() not in pids:
        return
    for pid in pids:
        if not _is_running(pid):
            with suppress(OSError):  # not allowed to; a scrape must work regardless
                mark_prometheus_process_dead(pid)


def _is_running(pid: int) -> bool:
    if sys.platform == "win32":
        return True  # can't tell: os.kill() would send it Ctrl+C
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # it runs, as another user
    return True


def _get_trace_exemplar() -> dict[str, str] | None:
    """Current OTel trace ID as a Prometheus exemplar, or ``None`` unless the trace
    is sampled: an unsampled trace is never exported, so the link would lead nowhere."""
    try:
        from opentelemetry import trace as otel_trace

        ctx = otel_trace.get_current_span().get_span_context()
        if ctx and ctx.is_valid and ctx.trace_flags.sampled:
            return {"TraceID": f"{ctx.trace_id:032x}"}
    except Exception:
        pass
    return None


def _exported_name(name: str) -> str:
    # prometheus_client adds _total to the counters.
    return f"fastapiobserver_{name.replace('.', '_')}"


def _create_library_metric(name: str, metric: Metric) -> Any:
    prometheus_client = _import_prometheus_client()
    if metric.is_gauge:
        return prometheus_client.Gauge(
            _exported_name(name), metric.description, metric.labels, multiprocess_mode="livesum"
        )
    return prometheus_client.Counter(_exported_name(name), metric.description, metric.labels)


class _PolledMetricsCollector:
    """Reads the polled metrics at each scrape."""

    def describe(self) -> list[Any]:
        return [self._empty_family(name) for name in POLLED_METRICS]

    def collect(self) -> Iterable[Any]:
        families: dict[str, Any] = {}
        for name, labels, value in read_polled_metrics():
            if name not in families:
                families[name] = self._empty_family(name)
            # States that aren't the current one have never been on /metrics, and an
            # alert on the series alone, without a comparison, would fire for them.
            if value or not name.endswith("_info"):
                families[name].add_metric(labels, value)
        return families.values()

    @staticmethod
    def _empty_family(name: str) -> Any:
        from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

        metric = POLLED_METRICS[name]
        family = GaugeMetricFamily if metric.is_gauge else CounterMetricFamily
        return family(_exported_name(name), metric.description, labels=metric.labels)


class _AllWorkersCollector:
    """In multiprocess mode, adds up what every worker wrote."""

    def collect(self) -> Any:
        from prometheus_client.multiprocess import MultiProcessCollector

        _forget_dead_workers()
        files = glob(os.path.join(_multiprocess_dir(), "*.db"))
        return MultiProcessCollector.merge([file for file in files if _has_content(file)])


def _has_content(file: str) -> bool:
    """False for a moment while a worker creates the file; reading it then raises."""
    try:
        return os.path.getsize(file) > 0
    except FileNotFoundError:  # another worker's scrape has just deleted it
        return False


class _PolledMetricsCopier:
    """In multiprocess mode, copies the polled metrics to this worker's files.

    A scrape reaches one worker, and ``prometheus_client`` adds up what all of them wrote.
    """

    def __init__(self) -> None:
        self._metrics = {
            name: _create_library_metric(name, metric) for name, metric in POLLED_METRICS.items()
        }
        self._counted: dict[tuple[str, tuple[str, ...]], float] = {}
        self._lock = threading.Lock()  # two apps in one process copy the same values

    def copy(self) -> None:
        try:
            with self._lock:
                for name, labels, value in read_polled_metrics():
                    self._copy_value(name, labels, value)
        except Exception:
            # The app must run without its metrics, and the next copy may work again.
            _LOGGER.exception("metrics.copy.failed", extra={"_skip_enrichers": True})

    def _copy_value(self, name: str, labels: tuple[str, ...], value: float) -> None:
        metric = self._metrics[name].labels(*labels) if labels else self._metrics[name]
        if POLLED_METRICS[name].is_gauge:
            metric.set(value)
            return
        counted = self._counted.get((name, labels), 0)
        # A lower value started again from zero, as it does when logging is set up again.
        metric.inc(value - counted if value >= counted else value)
        self._counted[name, labels] = value


@contextmanager
def copying_polled_metrics() -> Iterator[None]:
    """Keep this worker's polled metrics up to date for the others in multiprocess mode.

    For the app's lifespan, since a thread from before a fork wouldn't run in the worker.
    """
    copier = PrometheusMetricsBackend._POLLED_METRICS_COPIER
    if copier is None:
        yield
        return
    stopped = threading.Event()

    def keep_copying() -> None:
        while not stopped.wait(_COPY_INTERVAL_SECONDS):
            copier.copy()

    copier.copy()
    threading.Thread(target=keep_copying, name="fastapiobserver-metrics", daemon=True).start()
    try:
        yield
    finally:
        stopped.set()
        copier.copy()  # what was counted since, down to the last log line


class PrometheusMetricsBackend:
    """Prometheus request counter and latency histogram.

    With *exemplars_enabled*, observations carry the current OTel trace ID as an
    exemplar (visible in OpenMetrics output), enabling the metrics -> traces jump
    in Grafana. Exemplars are not supported by the multiprocess collector
    (``PROMETHEUS_MULTIPROC_DIR``), so they are disabled there with a warning.
    """

    _LOCK = threading.Lock()
    _REQUEST_COUNT: Any = None
    _REQUEST_LATENCY: Any = None
    _LIBRARY_METRICS: dict[str, Any] = {}
    _POLLED_METRICS_COPIER: _PolledMetricsCopier | None = None  # in multiprocess mode only

    def __init__(
        self,
        *,
        service: str,
        environment: str,
        exemplars_enabled: bool = False,
        latency_buckets_seconds: tuple[float, ...] = (),
    ) -> None:
        self.service = service
        self.environment = environment
        self._exemplars_enabled = exemplars_enabled

        if self._exemplars_enabled and _multiprocess_dir():
            _LOGGER.warning(
                "metrics.exemplars.disabled_in_multiprocess",
                extra={
                    "event": {
                        "message": (
                            "Prometheus exemplars are not compatible with "
                            "multiprocess mode. Exemplars have been disabled."
                        ),
                    },
                    "_skip_enrichers": True,
                },
            )
            self._exemplars_enabled = False

        prometheus_client = _import_prometheus_client()
        cls = PrometheusMetricsBackend
        with cls._LOCK:
            if cls._REQUEST_COUNT is None:
                try:
                    cls._REQUEST_LATENCY = prometheus_client.Histogram(
                        "http_request_duration_seconds",
                        "HTTP request latency",
                        _HTTP_LABELS,
                        buckets=latency_buckets_seconds or _DEFAULT_LATENCY_BUCKETS,
                    )
                    cls._REQUEST_COUNT = prometheus_client.Counter(
                        "http_requests_total",
                        "Total count of HTTP requests",
                        _HTTP_LABELS,
                    )
                except ValueError as exc:
                    raise RuntimeError(
                        "Another library or your app already registered http_requests_total or "
                        "http_request_duration_seconds with prometheus_client. Remove that "
                        "one, or turn these metrics off with OBS_METRICS_ENABLED=false."
                    ) from exc
                for name, metric in LIBRARY_METRICS.items():
                    cls._LIBRARY_METRICS[name] = _create_library_metric(name, metric)
                add_listener(cls._add_to_library_metric)
                if _multiprocess_dir():
                    cls._POLLED_METRICS_COPIER = _PolledMetricsCopier()
                else:
                    prometheus_client.REGISTRY.register(_PolledMetricsCollector())
                start_counting()

    @classmethod
    def _add_to_library_metric(cls, name: str, labels: tuple[str, ...], count: int) -> None:
        metric = cls._LIBRARY_METRICS[name]
        (metric.labels(*labels) if labels else metric).inc(count)

    def observe(
        self,
        method: str,
        path: str,
        status_code: int,
        duration_seconds: float,
    ) -> None:
        exemplar = _get_trace_exemplar() if self._exemplars_enabled else None
        labels = (self.service, self.environment, method, path, str(status_code))
        self._REQUEST_COUNT.labels(*labels).inc(exemplar=exemplar)
        self._REQUEST_LATENCY.labels(*labels).observe(duration_seconds, exemplar=exemplar)

    def mount_endpoint(
        self,
        app: FastAPI,
        *,
        path: str = "/metrics",
        metrics_format: MetricsFormat = "negotiate",
    ) -> None:
        mount_metrics_endpoint(app, path=path, metrics_format=metrics_format)


def _build_prometheus_metrics_backend(
    *,
    service: str,
    environment: str,
    exemplars_enabled: bool,
    latency_buckets_seconds: tuple[float, ...] = (),
) -> PrometheusMetricsBackend:
    _validate_multiprocess_dir()
    return PrometheusMetricsBackend(
        service=service,
        environment=environment,
        exemplars_enabled=exemplars_enabled,
        latency_buckets_seconds=latency_buckets_seconds,
    )


def _registry_to_scrape(by_name: bool) -> Any:
    """This process's metrics or, in multiprocess mode, those of every worker."""
    prometheus_client = _import_prometheus_client()
    if not _multiprocess_dir():
        return prometheus_client.REGISTRY
    # It learns the names from a second read of all files, so only when they matter.
    registry = prometheus_client.CollectorRegistry(auto_describe=by_name)
    registry.register(_AllWorkersCollector())
    return registry


def _metrics_endpoint(accept: str | None) -> Callable[[Request], Awaitable[Response]]:
    """Serve the metrics the way ``prometheus_client``'s own apps do.

    Rendering takes tens to hundreds of milliseconds on large apps and must not block
    the event loop, which ``make_asgi_app`` does. It gets a thread of its own, because
    the shared thread pool may be exhausted, which the metrics are there to show.
    A pinned *accept* overrides negotiation.
    """
    _import_prometheus_client()
    from prometheus_client.exposition import choose_encoder, gzip_accepted

    own_thread = CapacityLimiter(1)

    def render(request: Request) -> Response:
        encoder, content_type = choose_encoder(accept or request.headers.get("accept", ""))
        names = request.query_params.getlist("name[]")
        registry = _registry_to_scrape(by_name=bool(names))
        body = encoder(registry.restricted_registry(names) if names else registry)
        headers = {"Content-Type": content_type}
        if gzip_accepted(request.headers.get("accept-encoding", "")):
            body = gzip.compress(body)
            headers["Content-Encoding"] = "gzip"
        return Response(body, headers=headers)

    async def metrics(request: Request) -> Response:
        return await to_thread.run_sync(render, request, limiter=own_thread)

    return metrics


def mount_metrics_endpoint(
    app: FastAPI,
    path: str = "/metrics",
    *,
    metrics_format: MetricsFormat = "negotiate",
) -> None:
    """Serve Prometheus metrics at *path* (GET/HEAD, gzip when accepted).

    * ``"negotiate"``   — ``prometheus_client`` picks OpenMetrics or classic text
      from the ``Accept`` header.
    * ``"openmetrics"`` — always OpenMetrics (exemplars visible).
    * ``"prometheus"``  — always classic Prometheus text format.
    """
    path = normalize_path(path, default="/metrics")
    if any(getattr(route, "path", None) == path for route in app.routes):
        return
    endpoint = _metrics_endpoint(_FORCED_ACCEPT.get(metrics_format))
    app.routes.insert(0, Route(path, endpoint=endpoint, methods=["GET"]))
