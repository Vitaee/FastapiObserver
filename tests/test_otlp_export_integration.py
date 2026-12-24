from __future__ import annotations

import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from fastapiobserver import OTelSettings, ObservabilitySettings, install_observability
from fastapiobserver.otel import OTelLogsSettings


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
        deadline = time.monotonic() + 3
        while not received and time.monotonic() < deadline:
            time.sleep(0.05)

    assert any(path == "/v1/traces" and b"/ping" in body for path, body in received)


def test_exporting_debug_logs_does_not_create_more_logs_to_export() -> None:
    # At DEBUG, urllib3 logs each export request. Exported in turn, these lines kept
    # a flush going for as long as the Collector answered.
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http._log_exporter")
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
