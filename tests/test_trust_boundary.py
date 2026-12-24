from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from fastapiobserver import ObservabilitySettings, install_observability
from fastapiobserver.middleware import _resolve_request_id
from fastapiobserver.middleware.ip import _IpResolver
from fastapiobserver.request_context import get_request_id
from fastapiobserver.security import (
    TrustedProxyPolicy,
    is_trusted_client_ip,
    resolve_client_ip,
)


def _build_app(trusted_proxy_policy: TrustedProxyPolicy) -> FastAPI:
    app = FastAPI()

    @app.get("/request-id")
    def request_id() -> dict[str, str | None]:
        return {"request_id": get_request_id()}

    install_observability(
        app,
        ObservabilitySettings(app_name="test", service="test", environment="test"),
        trusted_proxy_policy=trusted_proxy_policy,
        metrics_enabled=False,
    )
    return app


def test_spoofed_request_id_is_ignored_for_untrusted_source() -> None:
    app = _build_app(TrustedProxyPolicy(enabled=True, trusted_cidrs=("127.0.0.1/32",)))
    client = TestClient(app)

    response = client.get("/request-id", headers={"x-request-id": "spoofed-id"})

    assert response.status_code == 200
    assert response.headers["x-request-id"] != "spoofed-id"
    assert response.json()["request_id"] == response.headers["x-request-id"]


def test_request_id_is_honored_when_trust_boundary_disabled() -> None:
    app = _build_app(TrustedProxyPolicy(enabled=False))
    client = TestClient(app)

    response = client.get("/request-id", headers={"x-request-id": "trusted-id"})

    assert response.status_code == 200
    assert response.headers["x-request-id"] == "trusted-id"
    assert response.json()["request_id"] == "trusted-id"


def test_resolve_request_id_accepts_only_trusted_valid_values() -> None:
    assert _resolve_request_id("request_123", True) == "request_123"
    assert _resolve_request_id("bad id with spaces", True) != "bad id with spaces"
    assert _resolve_request_id("request_123", False) != "request_123"


def test_forwarded_for_uses_rightmost_hop_outside_trusted_proxies() -> None:
    policy = TrustedProxyPolicy(honor_forwarded_headers=True)
    proxy = "10.0.0.5"

    def resolve(*values: bytes) -> str | None:
        return resolve_client_ip(proxy, [(b"x-forwarded-for", v) for v in values], policy)

    assert resolve(b"203.0.113.7") == "203.0.113.7"
    # Proxies append to whatever the client sent, so leftmost entries are forgeable.
    assert resolve(b"6.6.6.6, 203.0.113.7") == "203.0.113.7"
    assert resolve(b"6.6.6.6", b"203.0.113.7") == "203.0.113.7"
    assert resolve(b"203.0.113.7, 10.1.1.1") == "203.0.113.7"
    # Every hop is a trusted proxy: fall back to the leftmost one.
    assert resolve(b"10.2.2.2, 10.1.1.1") == "10.2.2.2"
    assert resolve() == proxy
    # Untrusted peers never get their forwarded headers honored.
    assert resolve_client_ip("198.51.100.1", [(b"x-forwarded-for", b"6.6.6.6")], policy) == (
        "198.51.100.1"
    )


@pytest.mark.parametrize(
    ("forwarded_for", "client_ip"),
    [
        # Azure's and AWS's load balancers can add the port.
        (b"203.0.113.7:51234", "203.0.113.7"),
        (b"[2001:db8::1]:443", "2001:db8::1"),
        (b"198.51.100.9, 10.0.0.5:44321", "198.51.100.9"),
        (b"198.51.100.9, ::ffff:10.0.0.5", "198.51.100.9"),
        (b"203.0.113.7, unknown", "unknown"),
    ],
)
def test_forwarded_addresses_are_read_as_proxies_write_them(
    forwarded_for: bytes, client_ip: str
) -> None:
    policy = TrustedProxyPolicy(honor_forwarded_headers=True)

    assert resolve_client_ip("10.0.0.5", [(b"x-forwarded-for", forwarded_for)], policy) == client_ip


def test_an_ipv4_peer_of_an_ipv6_socket_is_trusted_like_any_other() -> None:
    policy = TrustedProxyPolicy()

    assert is_trusted_client_ip("::ffff:10.0.0.5", policy)
    assert not is_trusted_client_ip("::ffff:203.0.113.7", policy)
    assert resolve_client_ip("::ffff:10.0.0.5", [], policy) == "10.0.0.5"


@pytest.mark.parametrize(
    ("policy", "accepted"),
    [
        (TrustedProxyPolicy(), True),
        (TrustedProxyPolicy(trusted_cidrs=("10.0.0.0/8",)), False),  # no local proxies
    ],
)
def test_request_id_of_a_local_proxy_is_accepted_when_uvicorn_hides_the_proxy(
    policy: TrustedProxyPolicy, accepted: bool
) -> None:
    server = ProxyHeadersMiddleware(_build_app(policy), trusted_hosts="127.0.0.1")
    client = TestClient(server, client=("127.0.0.1", 50000))
    headers = {"x-forwarded-for": "203.0.113.7", "x-request-id": "from-nginx"}

    response = client.get("/request-id", headers=headers)

    assert (response.json()["request_id"] == "from-nginx") is accepted


def test_a_proxy_on_a_unix_socket_is_local() -> None:
    resolver = _IpResolver(TrustedProxyPolicy())
    # What Uvicorn passes on for a Unix socket, and for TCP when the peer is already gone.
    unix_socket: dict[str, object] = {"client": None, "server": ("/run/app.sock", None)}
    unknown_peer: dict[str, object] = {"client": None, "server": ("10.0.0.1", 8000)}

    assert resolver.resolve(unix_socket, []) == (None, True)
    assert resolver.resolve(unknown_peer, []) == (None, False)


@pytest.mark.parametrize("honor_forwarded_headers", [False, True])
def test_trusting_forwarded_headers_is_warned_about_at_startup(
    caplog: pytest.LogCaptureFixture, honor_forwarded_headers: bool
) -> None:
    policy = TrustedProxyPolicy(enabled=True, honor_forwarded_headers=honor_forwarded_headers)
    with caplog.at_level(logging.WARNING, logger="fastapiobserver.security"):
        _IpResolver(policy)

    assert ("security.forwarded_headers.enabled" in caplog.messages) is honor_forwarded_headers
