from __future__ import annotations

import logging

from starlette.types import Scope

from ..security import (
    TrustedProxyPolicy,
    is_trusted_client_ip,
    resolve_client_ip,
)

_LOGGER = logging.getLogger("fastapiobserver.security")


def _extract_scope_client_ip(scope: Scope) -> str | None:
    client = scope.get("client")
    if not client:
        return None
    if isinstance(client, (tuple, list)) and client:
        client_ip = client[0]
        if isinstance(client_ip, str):
            return client_ip
    return None


def _extract_proxy_ip(scope: Scope) -> str | None:
    """The address of the proxy that sent the request, or of the client itself without one.

    For the proxies it trusts, by default one on the same host, Uvicorn replaces the
    address with the client's and sets port 0, which no connection has. The proxy's own
    address is lost then, so the proxy counts as local. One that connects over a Unix
    socket has no address, and is local.
    """
    client, server = scope.get("client"), scope.get("server")
    over_unix_socket = not client and server and server[1] is None  # (path, None)
    if over_unix_socket or (client and client[-1] == 0):
        return "127.0.0.1"
    return _extract_scope_client_ip(scope)


def is_trusted_source(scope: Scope, policy: TrustedProxyPolicy) -> bool:
    """Whether the request's identity headers count, such as its request ID."""
    return is_trusted_client_ip(_extract_proxy_ip(scope), policy)


class _IpResolver:
    def __init__(self, policy: TrustedProxyPolicy) -> None:
        self.policy = policy
        if policy.honor_forwarded_headers:
            _LOGGER.warning(
                "security.forwarded_headers.enabled",
                extra={
                    "event": {
                        "message": (
                            "X-Forwarded-For trust is enabled. "
                            "Ensure trusted_cidrs is locked to your proxy IPs only."
                        ),
                    },
                    "_skip_enrichers": True,
                },
            )

    def resolve(
        self,
        scope: Scope,
        headers: list[tuple[bytes, bytes]],
    ) -> tuple[str | None, bool]:
        client_ip = resolve_client_ip(_extract_scope_client_ip(scope), headers, self.policy)
        return client_ip, is_trusted_source(scope, self.policy)

__all__ = ["_IpResolver", "_extract_scope_client_ip", "is_trusted_source"]
