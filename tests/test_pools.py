from __future__ import annotations

import asyncio
import linecache
import logging
import threading
from typing import Any

import anyio.to_thread
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx2
import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.pool import QueuePool

from fastapiobserver import (
    ObservabilitySettings,
    RuntimeControlSettings,
    install_observability,
)
from fastapiobserver.db_queries import _checkout, connection_holders, count_queries
from fastapiobserver import pools

prometheus_client = pytest.importorskip("prometheus_client")


@pytest.fixture(autouse=True)
def _fresh_warnings() -> None:
    pools._last_warned.clear()


def _counted(name: str, **labels: str) -> float:
    return prometheus_client.REGISTRY.get_sample_value(name, labels) or 0.0


def _warnings(caplog: pytest.LogCaptureFixture, message: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == message]


def test_requests_waiting_for_a_thread_are_reported(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OBSERVABILITY_CONTROL_TOKEN", "test-token")
    app = FastAPI()
    release = threading.Event()

    @app.get("/sync")
    def sync_endpoint() -> dict[str, str]:  # runs in AnyIO's thread pool
        release.wait(5)
        return {}

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {}

    install_observability(
        app,
        ObservabilitySettings(),
        metrics_enabled=True,
        runtime_control_settings=RuntimeControlSettings(enabled=True),
    )

    async def main() -> str:
        async with app.router.lifespan_context(app):
            anyio.to_thread.current_default_thread_limiter().total_tokens = 1
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
                blocked = [asyncio.create_task(client.get("/sync")) for _ in range(2)]
                await asyncio.sleep(0.1)  # one call holds the only thread, one waits
                await client.get("/ping")  # starts while the pool is full
                await client.get("/ping")  # within a minute: no second warning
                async with asyncio.timeout(3):  # both answer without a free thread in the pool
                    metrics = (await client.get("/metrics")).text
                    control = await client.get(
                        "/_observability/control", headers={"authorization": "Bearer test-token"}
                    )
                assert control.status_code == 200
                assert not any(task.done() for task in blocked)
                release.set()
                await asyncio.gather(*blocked)
        return metrics

    counted = _counted("fastapiobserver_threadpool_saturated_total")
    with caplog.at_level(logging.WARNING, logger="fastapiobserver.pools"):
        metrics = asyncio.run(main())

    [warning] = _warnings(caplog, "threadpool.saturated")
    assert warning.event == {"busy": 1, "limit": 1, "waiting": 1}  # type: ignore[attr-defined]
    assert "fastapiobserver_threadpool_busy 1.0" in metrics
    assert "fastapiobserver_threadpool_limit 1.0" in metrics
    assert "fastapiobserver_threadpool_waiting 1.0" in metrics
    # One warning a minute; the counter has each request that started while full.
    assert _counted("fastapiobserver_threadpool_saturated_total") - counted == 4


class _QueuePool:
    """The part of SQLAlchemy's QueuePool that fastapi-observer reads."""

    def __init__(self, size: int, max_overflow: int) -> None:
        self._size = size
        self._max_overflow = max_overflow
        self.checked_out = 0

    def size(self) -> int:
        return self._size

    def checkedout(self) -> int:
        return self.checked_out


class _Engine:
    """A SQLAlchemy engine: weakly referenceable, with a pool and a URL."""

    def __init__(self, pool: _QueuePool) -> None:
        self.pool = pool
        self.url = make_url("postgresql://app:s3cret@db/orders?password=s3cret")


def test_a_full_database_pool_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    pool = _QueuePool(size=2, max_overflow=1)
    engines = [_Engine(pool), _Engine(_QueuePool(size=5, max_overflow=0))]  # one database
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {}

    install_observability(app, ObservabilitySettings(), metrics_enabled=True, db_engine=engines)
    exhausted = {"engine": "postgresql://app:***@db/orders"}
    name = "fastapiobserver_db_pool_exhausted_total"
    # Present before the first exhaustion, so that one shows as an increase.
    assert prometheus_client.REGISTRY.get_sample_value(name, exhausted) is not None
    counted = _counted(name, **exhausted)
    client = TestClient(app)
    with caplog.at_level(logging.WARNING, logger="fastapiobserver.pools"):
        client.get("/ping")  # 0 of 3 checked out
        pool.checked_out = 3
        client.get("/ping")
        client.get("/ping")  # within a minute: no second warning

    [warning] = _warnings(caplog, "db.pool_exhausted")
    assert warning.event == {  # type: ignore[attr-defined]
        **exhausted,
        "checked_out": 3,
        "limit": 3,
        "holders": [],  # this pool is a stand-in without SQLAlchemy's events
    }
    # The two pools share a label, so they are one series.
    metrics = prometheus_client.generate_latest().decode()
    label = 'engine="postgresql://app:***@db/orders"'
    assert f"fastapiobserver_db_pool_checked_out{{{label}}} 3.0" in metrics
    assert f"fastapiobserver_db_pool_limit{{{label}}} 8.0" in metrics
    assert metrics.count(f"fastapiobserver_db_pool_limit{{{label}}}") == 1
    assert _counted("fastapiobserver_db_pool_exhausted_total", **exhausted) - counted == 2
    # Found by name too, though there may have been no pool when /metrics was set up.
    by_name = client.get("/metrics", params={"name[]": "fastapiobserver_db_pool_limit"}).text
    assert f"fastapiobserver_db_pool_limit{{{label}}} 8.0" in by_name


def _full_pool_engine(size: int) -> Engine:
    return create_engine("sqlite://", poolclass=QueuePool, pool_size=size, max_overflow=0)


def _pop_line(holder: dict[str, Any]) -> str:
    """Remove the code location; return the source line it names."""
    holder.pop("code.function.name")
    path, line = holder.pop("code.file.path"), holder.pop("code.line.number")
    return linecache.getline(path, line).strip()


def test_a_full_pool_warning_names_who_holds_the_connections(
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = _full_pool_engine(4)
    app = FastAPI()
    release = asyncio.Event()

    @app.get("/reports/{report_id}")
    async def report(report_id: int) -> None:
        with engine.connect():
            await release.wait()

    @app.get("/export")
    async def export() -> None:
        with engine.connect():
            await release.wait()

    @app.get("/ping")
    async def ping() -> None:
        pass

    install_observability(app, metrics_enabled=False, db_engine=engine)

    async def main() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            with engine.connect():  # outside any request, as in a scheduled job
                await asyncio.sleep(0.05)
                holding = []
                for path in ("/export", "/reports/1", "/reports/2"):
                    holding.append(asyncio.create_task(client.get(path)))
                    await asyncio.sleep(0.02)
                await client.get("/ping")
                release.set()
                await asyncio.gather(*holding)

    with caplog.at_level(logging.WARNING, logger="fastapiobserver.pools"):
        asyncio.run(main())

    [warning] = _warnings(caplog, "db.pool_exhausted")
    holders = warning.event["holders"]  # type: ignore[attr-defined]
    assert [_pop_line(holder) for holder in holders] == [
        "with engine.connect():  # outside any request, as in a scheduled job",
        "with engine.connect():",
        "with engine.connect():",
    ]
    held_ms = [holder.pop("longest_held_ms") for holder in holders]
    assert held_ms == sorted(held_ms, reverse=True) and held_ms[0] >= 100 and held_ms[-1] >= 30
    assert holders == [
        {"connections": 1},
        {"route": "/export", "connections": 1},
        {"route": "/reports/{report_id}", "connections": 2},
    ]
    assert connection_holders(engine.pool) == []


def test_connections_that_finished_requests_never_returned_are_named_oldest_first() -> None:
    engine = _full_pool_engine(11)
    app = FastAPI()
    never_closed = []

    def leak() -> None:
        never_closed.append(engine.connect())

    for number in range(11):
        app.get(f"/leak/{number}")(leak)
    install_observability(app, metrics_enabled=False, db_engine=engine)
    client = TestClient(app)
    for number in range(11):
        client.get(f"/leak/{number}")

    holders = connection_holders(engine.pool)

    assert [holder["route"] for holder in holders] == [f"/leak/{n}" for n in range(10)]
    for connection in never_closed:
        connection.close()
    assert connection_holders(engine.pool) == []


def test_a_detached_connection_no_longer_counts_as_held() -> None:
    engine, other = _full_pool_engine(1), _full_pool_engine(1)
    count_queries(engine)
    count_queries(other)
    with engine.connect() as connection, other.connect():
        assert len(connection_holders(engine.pool)) == 1  # not the other engine's
        connection.detach()
        assert engine.pool.checkedout() == 0  # type: ignore[attr-defined]
        assert connection_holders(engine.pool) == []


def test_an_async_connection_is_placed_where_the_application_awaited_it() -> None:
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import AsyncAdaptedQueuePool

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=AsyncAdaptedQueuePool)
    count_queries(engine.sync_engine)

    async def main() -> list[dict[str, Any]]:
        async with engine.connect():
            holders = connection_holders(engine.sync_engine.pool)
        await engine.dispose()
        return holders

    [holder] = asyncio.run(main())
    assert _pop_line(holder) == "async with engine.connect():"


def test_threadpool_gauges_wait_for_an_app_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapiobserver.metrics import build_metrics_backend

    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    monkeypatch.setattr(pools, "_thread_limiter", None)
    build_metrics_backend(True)

    assert pools.thread_pool_usage() is None
    assert "fastapiobserver_threadpool_busy" not in prometheus_client.generate_latest().decode()


def test_every_pool_is_timed_once_after_engines_are_disposed() -> None:
    sqlalchemy = pytest.importorskip("sqlalchemy")
    engines = []
    for _ in range(20):  # a new pool can get the address of one that dispose() replaced
        engine = sqlalchemy.create_engine("sqlite://")
        engines.append(engine)
        count_queries(engine)
        assert list(engine.pool.dispatch.checkout) == [_checkout]
        engine.dispose()
        count_queries(engine)
        assert list(engine.pool.dispatch.checkout) == [_checkout]
