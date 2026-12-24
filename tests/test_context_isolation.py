"""Request context must not leak between requests that run at the same time."""

from __future__ import annotations

import asyncio
import logging
import random

import httpx2
import pytest
from fastapi import Depends, FastAPI

from fastapiobserver import (
    ObservabilitySettings,
    get_request_id,
    install_observability,
    set_user_context,
)
from fastapiobserver.logging import flush_logging
from fastapiobserver.request_context import get_user_context
from tests.helpers import capture_logs

_REQUESTS = 200


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/async/{n}")
    async def async_endpoint(n: int) -> dict[str, object]:
        set_user_context({"n": n})
        await asyncio.sleep(random.random() / 100)  # let other requests run in between
        return {"request_id": get_request_id(), "user": get_user_context()}

    @app.get("/sync/{n}")
    def sync_endpoint(n: int) -> dict[str, object]:
        set_user_context({"n": n})
        return {"request_id": get_request_id(), "user": get_user_context()}

    install_observability(app, ObservabilitySettings(), metrics_enabled=False)
    return app


def test_concurrent_requests_see_only_their_own_context() -> None:
    app = _app()

    async def main() -> list[tuple[int, str, httpx2.Response]]:
        transport = httpx2.ASGITransport(app=app)  # client 127.0.0.1: a trusted proxy
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:

            async def call(n: int) -> tuple[int, str, httpx2.Response]:
                request_id = f"req-{n}"
                kind = "async" if n % 2 else "sync"
                response = await client.get(f"/{kind}/{n}", headers={"x-request-id": request_id})
                return n, request_id, response

            return await asyncio.gather(*(call(n) for n in range(_REQUESTS)))

    results = asyncio.run(main())
    flush_logging()  # before pytest closes the captured stdout
    for n, request_id, response in results:
        assert response.json() == {"request_id": request_id, "user": {"n": n}}
        assert response.headers["x-request-id"] == request_id
    assert get_request_id() is None  # nothing left behind outside a request


async def _identify_async() -> None:
    set_user_context({"id": "u-1"})


def _identify_sync() -> None:  # in the thread pool, so in another context
    set_user_context({"id": "u-1"})


@pytest.mark.parametrize("identify", [_identify_async, _identify_sync])
def test_a_task_that_outlives_its_request_logs_its_request_id_and_user(identify) -> None:
    app = FastAPI()
    tasks: list[asyncio.Task[None]] = []

    async def finish_later(responded: asyncio.Event) -> None:
        await responded.wait()
        logging.getLogger("tests.later").info("finished late")

    @app.get("/start", dependencies=[Depends(identify)])
    async def start() -> None:
        tasks.append(asyncio.create_task(finish_later(responded)))

    install_observability(app, metrics_enabled=False)
    collector = capture_logs()
    responded = asyncio.Event()

    async def main() -> httpx2.Response:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/start")
        responded.set()
        await tasks[0]
        return response

    response = asyncio.run(main())
    flush_logging()

    messages = [payload["message"] for payload in collector.payloads]
    assert messages == ["request.completed", "finished late"]
    late = collector.payloads[1]
    assert late["request_id"] == response.headers["x-request-id"]
    assert late["user_context"] == {"id": "u-1"}
