"""OTLP metrics export installation."""

from __future__ import annotations

import logging
import math
from functools import partial
from typing import Any

from fastapi import FastAPI

from .._version import __version__
from ..config import ObservabilitySettings
from ..library_metrics import LIBRARY_METRICS, add_listener
from ..logging.volume import start_counting
from ..polled_metrics import POLLED_METRICS, read_polled_metrics
from ..pools import thread_pool_usage
from ..utils import endpoint_for_log
from .lifecycle import flush_on_app_shutdown
from .resource import (
    build_otlp_exporter,
    create_otel_resource,
    has_configured_provider,
    import_otel_module,
)
from .settings import OTelMetricsSettings, OTelSettings

_LOGGER = logging.getLogger("fastapiobserver.otel")
# What OpenTelemetry calls the server's latency histogram, now in seconds and formerly
# in milliseconds, with its units per second.
_LATENCY_HISTOGRAMS = {"http.server.request.duration": 1, "http.server.duration": 1000}
_instruments: dict[str, Any] = {}  # by the name in LIBRARY_METRICS


def install_otel_metrics(
    settings: ObservabilitySettings,
    otel_metrics_settings: OTelMetricsSettings,
    *,
    app: FastAPI | None = None,
    otel_settings: OTelSettings | None = None,
) -> Any | None:
    """Configure OTel metrics export via OTLP."""
    if not otel_metrics_settings.enabled:
        return None

    try:
        metrics_api = import_otel_module("opentelemetry.metrics")
        metrics_sdk = import_otel_module("opentelemetry.sdk.metrics")
        metrics_export = import_otel_module("opentelemetry.sdk.metrics.export")
    except RuntimeError:
        _LOGGER.warning(
            "otel.metrics.sdk_unavailable",
            extra={
                "event": {"message": "OTLP metrics export requires opentelemetry-sdk."},
                "_skip_enrichers": True,
            },
        )
        return None

    meter_provider = metrics_api.get_meter_provider()
    provider_owned = not has_configured_provider(meter_provider)

    if provider_owned:
        trace_otel = otel_settings or OTelSettings(
            service_name=settings.service,
            service_version=settings.version,
            environment=settings.environment,
        )
        reader = metrics_export.PeriodicExportingMetricReader(
            build_otlp_exporter("metrics", otel_metrics_settings),
            export_interval_millis=otel_metrics_settings.export_interval_millis,
        )
        meter_provider = metrics_sdk.MeterProvider(
            resource=create_otel_resource(settings, trace_otel),
            metric_readers=[reader],
            views=_latency_views(settings.metrics_latency_buckets_seconds),
        )
        metrics_api.set_meter_provider(meter_provider)
    elif otel_metrics_settings.otlp_endpoint:
        _LOGGER.warning(
            "otel.metrics.external_provider.detected",
            extra={
                "event": {
                    "provider_class": meter_provider.__class__.__name__,
                    "otlp_endpoint": endpoint_for_log(otel_metrics_settings.otlp_endpoint),
                },
                "_skip_enrichers": True,
            },
        )

    _create_instruments(meter_provider)
    flush_on_app_shutdown(app, meter_provider)
    _LOGGER.info(
        "otel.metrics.installed",
        extra={
            "event": {
                "endpoint": endpoint_for_log(otel_metrics_settings.otlp_endpoint) or "default",
                "protocol": otel_metrics_settings.protocol,
                "export_interval_millis": otel_metrics_settings.export_interval_millis,
                "provider_class": meter_provider.__class__.__name__,
            },
            "_skip_enrichers": True,
        },
    )
    return meter_provider


def _latency_views(buckets_seconds: tuple[float, ...]) -> list[Any]:
    """Give the server's latency histogram these buckets. Without any, it keeps its own."""
    if not buckets_seconds:
        return []
    view = import_otel_module("opentelemetry.sdk.metrics.view")
    return [
        view.View(
            instrument_name=name,
            aggregation=view.ExplicitBucketHistogramAggregation(
                [bucket * units for bucket in buckets_seconds]
            ),
        )
        for name, units in _LATENCY_HISTOGRAMS.items()
    ]


def _create_instruments(meter_provider: Any) -> None:
    """Give *meter_provider* the library metrics that Prometheus has on ``/metrics``."""
    meter = meter_provider.get_meter("fastapiobserver", __version__)
    for name, metric in LIBRARY_METRICS.items():
        create = meter.create_up_down_counter if metric.is_gauge else meter.create_counter
        instrument = create(f"fastapiobserver.{name}", description=metric.description)
        _instruments[name] = instrument
        if not metric.labels:
            instrument.add(0)  # exported from the start, so the first one shows as an increase
    add_listener(_add_to_instrument)

    for name, metric in POLLED_METRICS.items():
        create = (
            meter.create_observable_up_down_counter
            if metric.is_gauge
            else meter.create_observable_counter
        )
        create(
            f"fastapiobserver.{name}",
            callbacks=[partial(_observations, name)],
            description=metric.description,
        )
    start_counting()


def _add_to_instrument(name: str, labels: tuple[str, ...], count: int) -> None:
    _instruments[name].add(count, dict(zip(LIBRARY_METRICS[name].labels, labels)))


def _observations(name: str, _options: Any) -> list[Any]:
    """The current values of one polled metric, for an export."""
    if thread_pool_usage() is None:
        # No app has started here. It's the master process of Gunicorn's --preload,
        # whose own queue and pools would be added to those of its workers.
        return []
    observation = import_otel_module("opentelemetry.metrics").Observation
    return [
        observation(value, dict(zip(POLLED_METRICS[name].labels, labels)))
        for metric_name, labels, value in read_polled_metrics()
        # OpenTelemetry has no infinity, which is the limit of an unlimited pool.
        if metric_name == name and math.isfinite(value)
    ]
