"""Flush OTel providers when the FastAPI app shuts down.

Shutting them down is left to process exit: SDK providers register their own
``atexit`` shutdown (``shutdown_on_exit=True``). A provider is global, so one
app's lifespan ending mustn't stop it for other apps, or for this one if it
starts again.
"""

from __future__ import annotations

import logging
import threading
import time
import weakref
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

_LOGGER = logging.getLogger("fastapiobserver.otel")
_PROVIDERS: weakref.WeakKeyDictionary[FastAPI, list[Any]] = weakref.WeakKeyDictionary()
# For all of an app's providers together. force_flush() itself has no limit: it
# retries an unreachable Collector for each batch it holds.
_FLUSH_TIMEOUT_SECONDS = 5.0


def flush_on_app_shutdown(app: FastAPI | None, provider: Any) -> None:
    """Each time ``app``'s lifespan ends, export what ``provider`` holds."""
    if app is None:
        return
    providers = _PROVIDERS.get(app)
    if providers is not None:
        if provider not in providers:
            providers.append(provider)
        return
    providers = _PROVIDERS[app] = [provider]

    # Wrap the lifespan: Starlette 1.0 removed add_event_handler/on_shutdown.
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app_inst: FastAPI) -> AsyncGenerator[Any, None]:
        try:
            async with original_lifespan(app_inst) as state:
                yield state
        finally:
            _flush_all(providers)

    app.router.lifespan_context = lifespan


def _flush_all(providers: list[Any]) -> None:
    """Flush *providers* at the same time, waiting no longer than the deadline."""
    # Daemon threads, as Python waits for all others, an executor's too, at exit.
    threads = [
        threading.Thread(target=_flush, args=(provider,), daemon=True) for provider in providers
    ]
    deadline = time.monotonic() + _FLUSH_TIMEOUT_SECONDS
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    if any(thread.is_alive() for thread in threads):
        _LOGGER.warning(
            "otel.provider.flush.timed_out",
            extra={
                "event": {
                    "message": "Telemetry that was not exported by now may be lost.",
                    "timeout_seconds": _FLUSH_TIMEOUT_SECONDS,
                },
                "_skip_enrichers": True,
            },
        )


def _flush(provider: Any) -> None:
    try:
        provider.force_flush()
    except Exception:
        _LOGGER.debug(
            "otel.provider.lifecycle.failed",
            exc_info=True,
            extra={"_skip_enrichers": True},
        )
