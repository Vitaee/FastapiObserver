from __future__ import annotations

import math
from collections.abc import Collection
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

from fastapiobserver import install_observability, pools
from fastapiobserver.config import ObservabilitySettings
from fastapiobserver.library_metrics import LIBRARY_METRICS, report_metric
from fastapiobserver.logging import flush_logging, volume
from fastapiobserver.metrics import build_metrics_backend
from fastapiobserver.otel import (
    OTelMetricsSettings,
    OTelSettings,
    create_otel_resource,
    install_otel_metrics,
    install_otel,
    set_trace_sampling_ratio,
)
from fastapiobserver.polled_metrics import POLLED_METRICS
import fastapiobserver.otel as otel_module
import fastapiobserver.otel.resource as otel_resource_module
from tests.helpers import import_otel_logs, prometheus_name


def _without_opentelemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    lazy_import = otel_resource_module.lazy_import

    def fake_lazy_import(module_path: str, attr: str | None = None, *, package_hint=None):
        if module_path.startswith("opentelemetry"):
            raise RuntimeError("missing dependency")
        return lazy_import(module_path, attr=attr, package_hint=package_hint)

    monkeypatch.setattr(otel_resource_module, "lazy_import", fake_lazy_import)


def test_install_otel_missing_dependency_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_opentelemetry(monkeypatch)

    with pytest.raises(RuntimeError, match=r"pip install fastapi-observer\[otel\]"):
        install_otel(
            FastAPI(),
            ObservabilitySettings(),
            OTelSettings(enabled=True, service_name="svc"),
        )


def test_install_otel_metrics_missing_dependency_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _without_opentelemetry(monkeypatch)

    assert install_otel_metrics(
        ObservabilitySettings(),
        OTelMetricsSettings(enabled=True, protocol="grpc"),
    ) is None


def test_trace_sampling_ratio_is_clamped() -> None:
    assert set_trace_sampling_ratio(1.2) == 1.0
    assert set_trace_sampling_ratio(-0.5) == 0.0
    assert set_trace_sampling_ratio(0.33) == 0.33


def test_create_otel_resource_names_the_service_and_merges_extra_attributes() -> None:
    pytest.importorskip("opentelemetry.sdk.resources")

    resource = create_otel_resource(
        ObservabilitySettings(app_name="orders", service="orders", version="2.0.0"),
        OTelSettings(
            enabled=True,
            service_name="orders-api",
            service_version="2.0.0",
            environment="production",
            extra_resource_attributes={
                "k8s.namespace": "prod",
                "service.namespace": "platform",
            },
        ),
    )

    assert resource.attributes["service.name"] == "orders-api"
    assert resource.attributes["service.version"] == "2.0.0"
    assert resource.attributes["k8s.namespace"] == "prod"
    assert resource.attributes["service.namespace"] == "platform"


def test_otel_settings_parse_extra_resource_attributes_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "OTEL_RESOURCE_ATTRIBUTES",
        "k8s.namespace=prod,custom.team=platform%20team",
    )

    settings = OTelSettings.from_env()

    assert settings.extra_resource_attributes == {
        "k8s.namespace": "prod",
        "custom.team": "platform team",  # values are percent-encoded
    }


@pytest.mark.parametrize(
    ("normalize", "endpoint", "protocol", "expected"),
    [
        (otel_module.normalize_otlp_endpoint, "http://127.0.0.1:4318", "http/protobuf",
         "http://127.0.0.1:4318/v1/traces"),
        (otel_module.normalize_otlp_endpoint, "http://127.0.0.1:4318/custom/path",
         "http/protobuf", "http://127.0.0.1:4318/custom/path"),
        (otel_module.normalize_otlp_endpoint, "http://127.0.0.1:4317", "grpc",
         "http://127.0.0.1:4317"),
        (otel_module.normalize_otlp_metrics_endpoint, "http://127.0.0.1:4318", "http/protobuf",
         "http://127.0.0.1:4318/v1/metrics"),
    ],
)
def test_otlp_endpoint_normalization(normalize, endpoint, protocol, expected) -> None:
    assert normalize(endpoint, protocol) == expected


@pytest.mark.parametrize(
    ("normalize", "path"),
    [
        (otel_module.normalize_otlp_endpoint, "/v1/traces"),
        (otel_module.normalize_otlp_metrics_endpoint, "/v1/metrics"),
    ],
)
def test_grpc_otlp_endpoint_rejects_an_http_signal_path(normalize, path) -> None:
    with pytest.raises(ValueError, match=f"must not include '{path}'"):
        normalize(f"http://127.0.0.1:4317{path}", "grpc")


def test_http_logs_endpoint_gets_default_logs_path() -> None:
    import_otel_logs("opentelemetry.exporter.otlp.proto.http.log_exporter")
    from fastapiobserver.otel import OTelLogsSettings
    from fastapiobserver.otel.resource import build_otlp_exporter

    exporter = build_otlp_exporter(
        "logs",
        OTelLogsSettings(protocol="http/protobuf", otlp_endpoint="http://127.0.0.1:4318"),
    )
    assert exporter._endpoint == "http://127.0.0.1:4318/v1/logs"


def test_install_otel_metrics_replaces_default_proxy_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_api = pytest.importorskip("opentelemetry.metrics")
    sdk_metrics = pytest.importorskip("opentelemetry.sdk.metrics")
    sdk_export = pytest.importorskip("opentelemetry.sdk.metrics.export")
    import io

    import fastapiobserver.otel.metrics as otel_metrics_module

    monkeypatch.setattr(
        otel_metrics_module,
        "build_otlp_exporter",
        lambda *_: sdk_export.ConsoleMetricExporter(out=io.StringIO()),
    )

    provider = install_otel_metrics(
        ObservabilitySettings(),
        OTelMetricsSettings(enabled=True, otlp_endpoint="http://127.0.0.1:4317"),
    )

    assert isinstance(provider, sdk_metrics.MeterProvider)
    assert metrics_api.get_meter_provider() is provider


def _metric_reader() -> Any:
    metrics_api = pytest.importorskip("opentelemetry.metrics")
    sdk_metrics = pytest.importorskip("opentelemetry.sdk.metrics")
    reader = pytest.importorskip("opentelemetry.sdk.metrics.export").InMemoryMetricReader()
    metrics_api.set_meter_provider(sdk_metrics.MeterProvider(metric_readers=[reader]))
    return reader


def _exported(reader: Any) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    """Each series of the library, under the name that Prometheus gives it by default."""
    scopes = reader.get_metrics_data().resource_metrics[0].scope_metrics
    [library] = [scope for scope in scopes if scope.scope.name == "fastapiobserver"]
    return {
        (
            metric.name.replace(".", "_") + ("_total" if metric.data.is_monotonic else ""),
            tuple(point.attributes.items()),
        ): point.value
        for metric in library.metrics
        for point in metric.data.data_points
    }


def _on_metrics(names: Collection[str]) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    return {
        (sample.name, tuple(sample.labels.items())): sample.value
        for family in pytest.importorskip("prometheus_client").REGISTRY.collect()
        for sample in family.samples
        if sample.name in names
    }


def test_excluded_paths_stay_out_of_fastapis_own_metrics_without_tracing() -> None:
    pytest.importorskip("fastapi.telemetry")
    reader = _metric_reader()
    app = FastAPI()
    for path in ("/health", "/orders"):
        app.add_api_route(path, lambda: {})
    install_observability(app, otel_metrics_settings=OTelMetricsSettings(enabled=True))
    for path in ("/health", "/orders", "/metrics"):
        TestClient(app).get(path)

    routes = [
        point.attributes["http.route"]
        for scope in reader.get_metrics_data().resource_metrics[0].scope_metrics
        for metric in scope.metrics
        if metric.name == "http.server.request.duration"
        for point in metric.data.data_points
    ]
    assert routes == ["/orders"]


def test_library_metrics_have_the_same_names_over_otlp_and_on_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _metric_reader()
    reported = {
        prometheus_name(name, metric): metric.labels for name, metric in LIBRARY_METRICS.items()
    }

    # As in the master process of Gunicorn's --preload: no app has started, so there are
    # no pools or queue to add to those of the workers.
    monkeypatch.setattr(pools, "_thread_limiter", None)
    monkeypatch.setattr(volume, "COUNTING", False)
    for _ in range(2):  # a second app in the process must not count twice
        install_otel_metrics(ObservabilitySettings(), OTelMetricsSettings(enabled=True))
    assert volume.COUNTING
    # Without labels, there is one series: at zero from the start, so its first
    # increase is not missed.
    assert _exported(reader) == {(name, ()): 0 for name, labels in reported.items() if not labels}

    build_metrics_backend(True)
    for name, metric in LIBRARY_METRICS.items():
        report_metric(name, *(f"{label} value" for label in metric.labels))

    assert _exported(reader) == {
        (name, tuple((label, f"{label} value") for label in labels)): 1
        for name, labels in reported.items()
    }
    assert reported == {
        name: tuple(label for label, _ in labels) for name, labels in _on_metrics(reported)
    }


def test_pools_and_log_pipeline_are_exported_over_otlp_as_on_metrics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reader = _metric_reader()
    app = FastAPI()
    app.get("/orders")(lambda: [])
    unlimited = "sqlite:///unlimited.db"
    engines = [
        create_engine("sqlite://", poolclass=QueuePool, pool_size=2, max_overflow=1),
        create_engine(unlimited, poolclass=QueuePool, max_overflow=-1),
    ]
    install_observability(
        app,
        ObservabilitySettings(),
        metrics_enabled=True,
        otel_metrics_settings=OTelMetricsSettings(enabled=True),
        db_engine=engines,
    )
    names = {prometheus_name(name, metric) for name, metric in POLLED_METRICS.items()}
    with TestClient(app) as client:
        client.get("/orders")
        flush_logging()
        over_otlp = {
            series: value for series, value in _exported(reader).items() if series[0] in names
        }
        on_metrics = _on_metrics(names)

    assert {name for name, _ in on_metrics} == names
    assert on_metrics["fastapiobserver_db_pool_limit", (("engine", "sqlite://"),)] == 3
    # Without a limit there is nothing to export: OpenTelemetry has no infinity.
    no_limit = ("fastapiobserver_db_pool_limit", (("engine", unlimited),))
    assert on_metrics.items() - over_otlp.items() == {(no_limit, math.inf)}
    assert not [r for r in caplog.records if r.name.startswith("opentelemetry")]  # it would warn
    # Prometheus notices when a series is gone from /metrics. Over OTLP a state that
    # ended would stay for five minutes, so the others are there too, at zero.
    state = "fastapiobserver_sink_circuit_breaker_state_info"
    assert over_otlp.items() - on_metrics.items() == {
        ((state, (("sink", "stdout"), ("state", other))), 0) for other in ("open", "half_open")
    }


def test_hidden_routes_added_after_install_are_not_traced(span_exporter) -> None:
    import logging

    from fastapi.testclient import TestClient
    from opentelemetry import trace as trace_api

    from fastapiobserver import install_observability

    app = FastAPI()
    install_observability(
        app,
        ObservabilitySettings(app_name="test", service="svc"),
        metrics_enabled=False,
        otel_settings=OTelSettings(enabled=True),
    )
    # OTel's LoggingInstrumentor would add its own root handler that bypasses
    # the queue and redaction; tracing must not install one.
    assert not any(
        type(handler).__module__.startswith("opentelemetry")
        for handler in logging.getLogger().handlers
    )

    @app.get("/visible")
    def visible() -> None:
        return None

    @app.get("/internal", include_in_schema=False)
    def internal() -> None:
        return None

    with TestClient(app) as client:  # runs the lifespan, which discovers routes
        assert client.get("/visible").status_code == 200
        assert client.get("/internal").status_code == 200
        trace_api.get_tracer_provider().force_flush()

    server_spans = [s.name for s in span_exporter.get_finished_spans() if s.kind.name == "SERVER"]
    assert server_spans == ["GET /visible"]


def test_explicit_otel_settings_name_the_service_like_the_metrics_do() -> None:
    pytest.importorskip("opentelemetry.sdk.resources")
    from fastapiobserver.otel.resource import create_otel_resource

    settings = ObservabilitySettings(service="orders", version="2.3.1", environment="prod")
    resource = create_otel_resource(settings, OTelSettings(enabled=True))

    assert resource.attributes["service.name"] == "orders"
    assert resource.attributes["service.version"] == "2.3.1"
    assert resource.attributes["deployment.environment.name"] == "prod"
