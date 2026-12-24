"""FastAPI 0.142+ traces requests itself; fastapi-observer uses that and keeps
FastAPI's own log export out of the way of redaction."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from fastapiobserver import (
    ObservabilitySettings,
    OTelLogsSettings,
    OTelSettings,
    RuntimeControlSettings,
    install_observability,
)
from fastapiobserver.logging import shutdown_logging
import fastapiobserver.otel.logs as otel_logs_module
from tests.helpers import capture_logs, import_otel_logs

pytest.importorskip("fastapi.telemetry")
trace_api = pytest.importorskip("opentelemetry.trace")


def _server_spans(exporter: Any) -> list[Any]:
    trace_api.get_tracer_provider().force_flush()
    return [s for s in exporter.get_finished_spans() if s.kind == trace_api.SpanKind.SERVER]


def test_requests_are_traced_by_fastapi_itself(span_exporter: Any) -> None:
    settings = ObservabilitySettings()
    app = FastAPI()

    @app.get("/orders/{order_id}")
    def order(order_id: str) -> dict[str, str]:
        return {}

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {}

    @app.get("/internal", include_in_schema=False)
    def internal() -> dict[str, str]:
        return {}

    install_observability(app, settings, otel_settings=OTelSettings(enabled=True))
    collector = capture_logs(settings)
    with TestClient(app) as client:  # the lifespan adds hidden routes to the exclusions
        for path in ("/orders/1", "/healthz", "/internal"):
            client.get(path)
    shutdown_logging()

    [span] = _server_spans(span_exporter)  # excluded and hidden routes aren't traced
    assert span.instrumentation_scope.name == "fastapi"
    assert span.name == "GET /orders/{order_id}"
    [completed] = [
        p
        for p in collector.payloads
        if p["message"] == "request.completed" and p["event"]["path"] == "/orders/1"
    ]
    assert completed["trace_id"] == f"{span.context.trace_id:032x}"
    assert completed["span_id"] == f"{span.context.span_id:016x}"


def test_hidden_routes_leave_the_traces_of_visible_ones_alone(
    monkeypatch: pytest.MonkeyPatch, span_exporter: Any
) -> None:
    monkeypatch.setenv("OBSERVABILITY_CONTROL_TOKEN", "test-token")
    app = FastAPI()

    @app.get("/graphql", include_in_schema=False)
    def graphql_ide() -> None: ...

    @app.post("/graphql")
    def graphql() -> None: ...

    @app.get("/hidden", include_in_schema=False)
    def hidden() -> None: ...

    @app.get("/{path:path}", include_in_schema=False)
    def single_page_app(path: str) -> None: ...

    control = RuntimeControlSettings(enabled=True, path="/ops/control")
    install_observability(
        app,
        ObservabilitySettings(),
        otel_settings=OTelSettings(enabled=True),
        runtime_control_settings=control,
    )
    with TestClient(app) as client:
        client.post("/graphql")
        client.get("/hidden")
        client.get("/ops/control")
    shutdown_logging()

    assert [span.name for span in _server_spans(span_exporter)] == ["POST /graphql"]


def test_instrumentation_traces_when_fastapi_tracing_is_off(span_exporter: Any) -> None:
    app = FastAPI(telemetry={"tracing": False})  # as on FastAPI before 0.142

    @app.get("/orders/{order_id}")
    def order(order_id: str) -> dict[str, str]:
        return {}

    install_observability(app, ObservabilitySettings(), otel_settings=OTelSettings(enabled=True))
    TestClient(app).get("/orders/1")
    shutdown_logging()

    [span] = _server_spans(span_exporter)
    assert span.instrumentation_scope.name == "opentelemetry.instrumentation.fastapi"


@pytest.mark.parametrize("native", [True, False])
def test_only_trusted_senders_can_continue_a_trace(span_exporter: Any, native: bool) -> None:
    app = FastAPI(telemetry={"tracing": native})

    @app.get("/orders")
    def orders() -> dict[str, str]:
        return {}

    install_observability(
        app,
        ObservabilitySettings(),
        otel_settings=OTelSettings(enabled=True, trace_sampling_ratio=0.0),
    )
    for sender, trace_id in (("8.8.8.8", "a" * 32), ("10.0.0.7", "c" * 32)):
        TestClient(app, client=(sender, 4242)).get(
            "/orders", headers={"traceparent": f"00-{trace_id}-{'b' * 16}-01"}
        )
    shutdown_logging()

    # Without a sampled parent, nothing is recorded at a ratio of 0.
    [span] = _server_spans(span_exporter)
    assert f"{span.context.trace_id:032x}" == "c" * 32


def test_the_exclusions_of_the_application_still_apply(span_exporter: Any) -> None:
    app = FastAPI(telemetry={"exclude": lambda scope: scope["path"].startswith("/internal/")})

    @app.get("/{path:path}")
    def anything(path: str) -> dict[str, str]:
        return {}

    install_observability(app, ObservabilitySettings(), otel_settings=OTelSettings(enabled=True))
    for path in ("/internal/jobs", "/healthz", "/orders"):
        TestClient(app).get(path)
    TestClient(app, root_path="/api").get("/api/healthz")  # as with `uvicorn --root-path /api`
    shutdown_logging()

    [span] = _server_spans(span_exporter)
    assert span.attributes["url.path"] == "/orders"


@pytest.mark.parametrize("tracing", [False, True])
def test_fastapi_does_not_export_its_own_logs_past_redaction(
    monkeypatch: pytest.MonkeyPatch, span_exporter: Any, tracing: bool
) -> None:
    in_memory_logs = import_otel_logs("opentelemetry.sdk.logs.export")
    logs_api = import_otel_logs("opentelemetry.logs")
    exported = in_memory_logs.InMemoryLogRecordExporter()
    monkeypatch.setattr(otel_logs_module, "build_otlp_exporter", lambda *_: exported)
    app = FastAPI()

    @app.get("/boom")
    def boom() -> dict[str, str]:
        raise RuntimeError("upstream rejected token=sk_live_secret")

    install_observability(
        app,
        ObservabilitySettings(),
        otel_settings=OTelSettings(enabled=tracing),
        otel_logs_settings=OTelLogsSettings(enabled=True, logs_mode="otlp"),
    )
    TestClient(app, raise_server_exceptions=False).get("/boom")
    shutdown_logging()
    logs_api.get_logger_provider().force_flush()

    scopes = {record.instrumentation_scope.name for record in exported.get_finished_logs()}
    assert "fastapiobserver.middleware" in scopes  # ours, redacted, still exported
    assert "fastapi" not in scopes
