from __future__ import annotations

import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI

from fastapiobserver.otel import lifecycle
from fastapiobserver.otel.lifecycle import flush_on_app_shutdown
from tests.helpers import run_lifespan


class _Provider:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def force_flush(self) -> None:
        self.calls.append("flush")

    def shutdown(self) -> None:
        self.calls.append("shutdown")


def test_flush_on_app_shutdown_flushes_each_lifespan_and_never_shuts_down() -> None:
    # The provider is global, and the app may start again, as a reused TestClient
    # does. Process exit shuts it down through the SDK's own atexit hook.
    app = FastAPI()
    calls: list[str] = []
    provider = _Provider(calls)

    flush_on_app_shutdown(app, provider)
    flush_on_app_shutdown(app, provider)

    run_lifespan(app)
    run_lifespan(app)
    assert calls == ["flush", "flush"]


def test_flush_on_app_shutdown_runs_after_custom_lifespan() -> None:
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        events.append("startup")
        yield
        events.append("app-shutdown")

    app = FastAPI(lifespan=lifespan)
    flush_on_app_shutdown(app, _Provider(events))

    run_lifespan(app)
    assert events == ["startup", "app-shutdown", "flush"]


def test_a_provider_that_cannot_flush_delays_shutdown_only_until_the_deadline(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    released = threading.Event()

    class StuckProvider:
        def force_flush(self) -> None:
            released.wait(30)

    calls: list[str] = []
    app = FastAPI()
    flush_on_app_shutdown(app, StuckProvider())
    flush_on_app_shutdown(app, _Provider(calls))
    monkeypatch.setattr(lifecycle, "_FLUSH_TIMEOUT_SECONDS", 0.2)

    started = time.monotonic()
    run_lifespan(app)
    released.set()

    assert time.monotonic() - started < 2
    assert calls == ["flush"]  # not held up by the one before it
    assert "otel.provider.flush.timed_out" in caplog.messages
