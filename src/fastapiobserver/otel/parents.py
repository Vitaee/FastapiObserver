"""Whose trace a request may continue.

A client that isn't trusted could otherwise choose the trace ID in the logs, attach its
request to someone else's trace, and have it recorded whatever the sampling ratio.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

from .. import propagation
from ..middleware.ip import is_trusted_source
from ..security import TrustedProxyPolicy


def ignore_untrusted_parent(scope: MutableMapping[str, Any], policy: TrustedProxyPolicy) -> None:
    """Take the trace headers out of a request that no trusted proxy sent."""
    if "headers" not in scope or is_trusted_source(scope, policy):
        return
    from opentelemetry import propagate

    # The library reads the request ID itself, and checks the sender when it does.
    names = propagate.get_global_textmap().fields - {propagation._request_id_header}
    trace_headers = {name.lower().encode("latin-1") for name in names}
    scope["headers"] = [
        header for header in scope["headers"] if header[0].lower() not in trace_headers
    ]


class UntrustedParentFilter:
    """Applies :func:`ignore_untrusted_parent` around OpenTelemetry's own middleware."""

    def __init__(self, app: ASGIApp, policy: TrustedProxyPolicy) -> None:
        self.app = app
        self.policy = policy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        ignore_untrusted_parent(scope, self.policy)
        await self.app(scope, receive, send)
