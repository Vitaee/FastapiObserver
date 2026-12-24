import functools
import ipaddress

from .policy import TrustedProxyPolicy

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


@functools.lru_cache(maxsize=1024)
def is_trusted_client_ip(client_ip: str | None, policy: TrustedProxyPolicy) -> bool:
    if not policy.enabled:
        return True
    address = _parse_address(client_ip)
    if address is None:
        return False
    networks = [network for cidr in policy.trusted_cidrs if (network := _parse_network(cidr))]
    return any(form in network for network in networks for form in (address, _as_ipv4(address)))


def resolve_client_ip(
    client_ip: str | None,
    headers: list[tuple[bytes, bytes]],
    policy: TrustedProxyPolicy,
) -> str | None:
    """The address of the peer, or of the client that its trusted proxies forward for."""
    if policy.honor_forwarded_headers and is_trusted_client_ip(client_ip, policy):
        client_ip = _forwarded_client_ip(headers, policy) or client_ip
    address = _parse_address(client_ip)
    return client_ip if address is None else str(_as_ipv4(address))


def invalid_trusted_cidrs(policy: TrustedProxyPolicy) -> list[str]:
    """The trusted networks that can't be read, and so match no address."""
    if not policy.enabled:
        return []
    return [cidr for cidr in policy.trusted_cidrs if _parse_network(cidr) is None]


def _forwarded_client_ip(
    headers: list[tuple[bytes, bytes]], policy: TrustedProxyPolicy
) -> str | None:
    # Each proxy appends the address it received the request from, so only the
    # right-hand entries can be trusted; the left ones are whatever the client sent.
    # Walk right to left and return the first hop that is not a trusted proxy.
    # Repeated header lines form one list.
    hops = [
        hop.strip()
        for k, v in headers
        if k.lower() == b"x-forwarded-for"
        for hop in v.decode("latin1").split(",")
        if hop.strip()
    ]
    for hop in reversed(hops):
        if not is_trusted_client_ip(hop, policy):
            return hop
    return hops[0] if hops else None


@functools.lru_cache(maxsize=1024)
def _parse_address(text: str | None) -> _Address | None:
    """Read an address as servers and proxies write it, some with the port."""
    host = (text or "").strip()
    if host.startswith("["):  # [2001:db8::1]:443
        host = host[1:].partition("]")[0]
    elif host.count(":") == 1:  # 203.0.113.7:443
        host = host.partition(":")[0]
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _as_ipv4(address: _Address) -> _Address:
    """10.0.0.5 for ``::ffff:10.0.0.5``, its form on a socket for both IP versions."""
    return getattr(address, "ipv4_mapped", None) or address


@functools.lru_cache(maxsize=256)
def _parse_network(cidr: str) -> _Network | None:
    try:
        return ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None


__all__ = ["is_trusted_client_ip", "resolve_client_ip"]
