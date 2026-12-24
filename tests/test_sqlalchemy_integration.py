"""Actual optional instrumentor and SQLite operations; also run from the wheel."""

import asyncio
import gc
import importlib.metadata
import weakref
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fastapiobserver import ObservabilitySettings, OTelSettings, install_observability
from fastapiobserver.db_tracing import instrument_sqlalchemy, uninstrument_sqlalchemy
from fastapiobserver.logging import shutdown_logging
from tests.helpers import capture_logs


def test_engines_that_the_application_instrumented_itself_stay_traced(span_exporter):
    instrumentation = pytest.importorskip("opentelemetry.instrumentation.sqlalchemy")
    import sqlalchemy
    from opentelemetry import trace

    uninstrument_sqlalchemy()
    instrumentation.SQLAlchemyInstrumentor().instrument()
    try:
        orders, reports = [sqlalchemy.create_engine("sqlite://") for _ in range(2)]
        install_observability(
            FastAPI(), otel_settings=OTelSettings(enabled=True), metrics_enabled=False,
            db_engine=orders,
        )
        for engine in (orders, reports):
            with engine.connect() as connection:
                connection.execute(sqlalchemy.text("select 1"))
        trace.get_tracer_provider().force_flush()
        names = [span.name for span in span_exporter.get_finished_spans()]
        assert sum(name.startswith("select") for name in names) == 2
    finally:
        uninstrument_sqlalchemy()
        shutdown_logging()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_real_sql_spans_and_query_totals_share_the_server_trace(asynchronous, span_exporter):
    pytest.importorskip("opentelemetry.instrumentation.sqlalchemy")
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    uninstrument_sqlalchemy()
    engines = [create_async_engine("sqlite+aiosqlite://", poolclass=NullPool)
               if asynchronous else create_engine("sqlite://", poolclass=NullPool)
               for _ in range(2)]
    connections = {"opened": 0, "closed": 0}

    def opened(*_):
        connections["opened"] += 1

    def closed(*_):
        connections["closed"] += 1

    for engine in engines:
        pool = engine.sync_engine.pool if asynchronous else engine.pool
        event.listen(pool, "connect", opened)
        event.listen(pool, "close", closed)
    app = FastAPI()

    @app.get("/queries")
    async def queries():
        for engine in engines:
            if asynchronous:
                async with engine.connect() as connection:
                    for number in range(6):
                        await connection.execute(text("SELECT :number"), {"number": number})
            else:
                with engine.connect() as connection:
                    for number in range(6):
                        connection.execute(text("SELECT :number"), {"number": number})
        return {"ok": True}

    install_observability(
        app, ObservabilitySettings(), db_engine=engines, db_commenter_enabled=False,
        otel_settings=OTelSettings(enabled=True), metrics_enabled=False,
    )
    collector = capture_logs()
    try:
        with TestClient(app) as client:
            response = client.get("/queries")
        shutdown_logging()
        assert response.status_code == 200
        [completed] = [p for p in collector.payloads if p["message"] == "request.completed"]
        assert completed["event"]["db"]["count"] == 12
        spans = span_exporter.get_finished_spans()
        queries = [s for s in spans if s.attributes.get("db.statement", "").startswith("SELECT")]
        servers = [s for s in spans if s.kind.name == "SERVER"]
        assert len(queries) == 12
        assert len(servers) == 1
        assert {s.context.trace_id for s in queries} == {servers[0].context.trace_id}
        assert completed["trace_id"] == f"{servers[0].context.trace_id:032x}"
        assert all(s.parent is not None for s in queries)
        [diagnostic] = [event for event in servers[0].events
                        if event.name == "fastapiobserver.db.n_plus_one"]
        assert diagnostic.attributes["count"] == 12
        assert "SELECT" not in str(diagnostic.attributes)
        # Connections opened on the TestClient loop must close there too.
        assert connections == {"opened": 2, "closed": 2}
    finally:
        uninstrument_sqlalchemy()
        for engine in engines:
            if asynchronous:
                asyncio.run(engine.dispose())
            else:
                engine.dispose()


def test_repeated_and_slow_statements_are_recognized_under_their_trace_comments(span_exporter):
    pytest.importorskip("opentelemetry.instrumentation.sqlalchemy")
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.pool import NullPool

    uninstrument_sqlalchemy()
    engine = create_engine("sqlite://", poolclass=NullPool)
    app = FastAPI()

    @app.get("/orders")
    def list_orders():
        with engine.connect() as connection:
            for number in range(10):
                connection.execute(text("SELECT :number"), {"number": number})
        return {}

    settings = ObservabilitySettings(slow_query_ms=0.0001)  # every statement is slow
    install_observability(
        app, settings, db_engine=engine, otel_settings=OTelSettings(enabled=True),
        metrics_enabled=False,
    )
    executed = []  # as the driver gets them: attached after OpenTelemetry's listener
    event.listen(engine, "before_cursor_execute", lambda *args: executed.append(args[2]))
    collector = capture_logs(settings)
    try:
        client = TestClient(app)
        for _ in range(3):
            client.get("/orders")
        shutdown_logging()
    finally:
        uninstrument_sqlalchemy()
        engine.dispose()

    assert len(set(executed)) == 30  # each carries its own traceparent
    warnings = [p["event"] for p in collector.payloads if p["level"] == "WARNING"]
    fingerprint = sha256(b"SELECT ?").hexdigest()
    assert {w["statement_fingerprint"] for w in warnings} == {fingerprint}
    assert [p["message"] for p in collector.payloads if p["level"] == "WARNING"] == [
        "db.n_plus_one", "db.slow_query",
    ]


def test_an_instrumented_engine_is_freed_once_the_application_drops_it():
    sa = pytest.importorskip("sqlalchemy")
    pytest.importorskip("opentelemetry.instrumentation.sqlalchemy")
    try:
        engine = sa.create_engine("sqlite://")
        instrument_sqlalchemy(engine)
        freed = weakref.ref(engine)
        del engine
        gc.collect()
        assert freed() is None
        instrument_sqlalchemy(sa.create_engine("sqlite://"))
    finally:
        uninstrument_sqlalchemy()


def test_installed_distribution_includes_types_when_running_from_wheel():
    import fastapiobserver

    location = Path(fastapiobserver.__file__).parent
    assert (location / "py.typed").is_file()
    assert importlib.metadata.version("fastapi-observer") == fastapiobserver.__version__
