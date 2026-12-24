from __future__ import annotations

import logging
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from fastapiobserver import OTelSettings, ObservabilitySettings, install_observability
from fastapiobserver.otel import OTelLogsSettings, OTelMetricsSettings, install_otel_metrics
from tests.helpers import import_otel_logs


@contextmanager
def _collector() -> Generator[tuple[str, list[tuple[str, bytes]]], None, None]:
    """A Collector's endpoint, and the path and body of each export it received."""
    received: list[tuple[str, bytes]] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            received.append((self.path, self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", received
    finally:
        server.shutdown()
        server.server_close()


def _last_metrics(received: list[tuple[str, bytes]]) -> dict[str, Any]:
    """The metrics of the last export, by name."""
    service = pytest.importorskip("opentelemetry.proto.collector.metrics.v1.metrics_service_pb2")
    path, body = received[-1]
    assert path == "/v1/metrics"
    [resource] = service.ExportMetricsServiceRequest.FromString(body).resource_metrics
    return {metric.name: metric for scope in resource.scope_metrics for metric in scope.metrics}


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    return app


def test_spans_are_exported_to_an_otlp_http_collector() -> None:
    trace_api = pytest.importorskip("opentelemetry.trace")
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    app = _app()
    with _collector() as (endpoint, received):
        install_observability(
            app,
            ObservabilitySettings(app_name="orders-api", service="orders", environment="test"),
            metrics_enabled=False,
            otel_settings=OTelSettings(
                enabled=True, protocol="http/protobuf", otlp_endpoint=endpoint
            ),
        )
        assert TestClient(app).get("/ping").status_code == 200
        trace_api.get_tracer_provider().force_flush()
        deadline = time.monotonic() + 15
        while not received and time.monotonic() < deadline:
            time.sleep(0.05)

    assert any(path == "/v1/traces" and b"/ping" in body for path, body in received)


def test_diagnostics_are_counted_at_an_otlp_http_collector() -> None:
    metrics_api = pytest.importorskip("opentelemetry.metrics")
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.metric_exporter")
    sqlalchemy = pytest.importorskip("sqlalchemy")
    app = FastAPI()

    @app.get("/orders/{order_id}")
    def order(order_id: int) -> None:
        pass

    with _collector() as (endpoint, received):
        install_observability(
            app,
            metrics_enabled=False,
            otel_metrics_settings=OTelMetricsSettings(
                enabled=True, protocol="http/protobuf", otlp_endpoint=endpoint
            ),
            db_engine=sqlalchemy.create_engine("sqlite://", poolclass=sqlalchemy.QueuePool),
        )
        with TestClient(app) as client:
            assert client.get("/orders/first").status_code == 422
        metrics_api.get_meter_provider().shutdown()  # its last export needs the Collector

    exported = _last_metrics(received)
    [errors] = exported["fastapiobserver.http.validation_errors"].sum.data_points
    assert errors.as_int == 1
    assert {label.key: label.value.string_value for label in errors.attributes} == {
        "route": "/orders/{order_id}", "field": "path.order_id",
    }
    [exhausted] = exported["fastapiobserver.db.pool_exhausted"].sum.data_points
    assert exhausted.as_int == 0  # there before the first time


def test_latency_buckets_apply_to_the_servers_histogram_over_otlp() -> None:
    metrics_api = pytest.importorskip("opentelemetry.metrics")
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.metric_exporter")
    server_seconds, server_milliseconds, client = names = (
        "http.server.request.duration", "http.server.duration", "http.client.request.duration",
    )
    with _collector() as (endpoint, received):
        install_otel_metrics(
            ObservabilitySettings(metrics_latency_buckets_seconds=(0.07, 30)),
            OTelMetricsSettings(enabled=True, protocol="http/protobuf", otlp_endpoint=endpoint),
        )
        for name in names:
            metrics_api.get_meter("instrumentation").create_histogram(name).record(1)
        metrics_api.get_meter_provider().shutdown()

    exported = _last_metrics(received)
    bounds = {name: exported[name].histogram.data_points[0].explicit_bounds for name in names}
    assert bounds[server_seconds] == [0.07, 30]
    assert bounds[server_milliseconds] == [70, 30_000]
    assert len(bounds[client]) > 2  # keeps its own


def test_values_that_otlp_has_no_type_for_are_exported_as_text() -> None:
    import_otel_logs("opentelemetry.exporter.otlp.proto.http.log_exporter")
    service = pytest.importorskip("opentelemetry.proto.collector.logs.v1.logs_service_pb2")
    app = _app()
    with _collector() as (endpoint, received):
        install_observability(
            app,
            metrics_enabled=False,
            otel_logs_settings=OTelLogsSettings(
                enabled=True, logs_mode="otlp", protocol="http/protobuf", otlp_endpoint=endpoint
            ),
        )
        with TestClient(app):
            logging.getLogger("tests").info("paid", extra={"event": {
                "id": UUID(int=1), "total": Decimal("9.90"), "big": 2**64, "name": "a\ud800b",
            }})

    [event] = [
        attribute.value
        for _, body in received
        for resource in service.ExportLogsServiceRequest.FromString(body).resource_logs
        for scope in resource.scope_logs
        for record in scope.log_records if '"paid"' in record.body.string_value
        for attribute in record.attributes if attribute.key == "event"
    ]
    assert {item.key: item.value.string_value for item in event.kvlist_value.values} == {
        "id": str(UUID(int=1)), "total": "9.90", "big": str(2**64), "name": "a?b",
    }


def test_exporting_debug_logs_does_not_create_more_logs_to_export() -> None:
    # At DEBUG, urllib3 logs each export request. Exported in turn, these lines kept
    # a flush going for as long as the Collector answered.
    import_otel_logs("opentelemetry.exporter.otlp.proto.http.log_exporter")
    app = _app()
    with _collector() as (endpoint, received):
        install_observability(
            app,
            ObservabilitySettings(log_level="DEBUG"),
            metrics_enabled=False,
            otel_logs_settings=OTelLogsSettings(
                enabled=True, logs_mode="otlp", protocol="http/protobuf", otlp_endpoint=endpoint
            ),
        )
        with TestClient(app) as client:
            assert client.get("/ping").status_code == 200

    exported = b"".join(body for _, body in received)
    assert b"request.completed" in exported
    assert b"/v1/logs" not in exported  # in urllib3's line about the export
    assert len(received) < 10
