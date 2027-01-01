"""Shared client attribution for authentication and security audit records."""
import functools
import ipaddress

from fastapi import Request
from app.core.config import settings


# Loopback is always a trusted proxy (a reverse proxy on the same host). Any
# other proxy must be named in TRUSTED_PROXIES: trusting every private address
# let any LAN host pick its own rate-limit key and audit address.
_LOOPBACK_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)


@functools.lru_cache(maxsize=8)
def _trusted_networks(configured: str, include_loopback: bool = True) -> tuple:
    networks = list(_LOOPBACK_NETWORKS) if include_loopback else []
    for entry in configured.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue  # A typo must not widen trust; it simply trusts nothing.
    return tuple(networks)


def _is_trusted_proxy(host: str, *, include_loopback: bool = True) -> bool:
    """Whether the direct peer is a configured proxy (or loopback for attribution)."""
    try:
        addr = ipaddress.ip_address(host)
    except (ValueError, TypeError):
        return False
    candidates = [addr]
    if addr.version == 6 and addr.ipv4_mapped is not None:
        candidates.append(addr.ipv4_mapped)
    networks = _trusted_networks(settings.trusted_proxies or "", include_loopback)
    return any(a in net for a in candidates for net in networks)


def is_configured_proxy(host: str) -> bool:
    """TLS attestation needs explicit proxy trust, not implicit loopback trust.

    Loopback is trusted by default only for client-address attribution.
    """
    return _is_trusted_proxy(host, include_loopback=False)


def _is_port(text: str) -> bool:
    return text.isascii() and text.isdigit()


def _hop_address(hop: str) -> str:
    """One X-Forwarded-For entry without a port: ``1.2.3.4:5678`` -> ``1.2.3.4``,
    ``[::1]:80`` and ``[::1]`` -> ``::1``. A bare IPv6 address, or anything that
    is not ``host:port``, is returned unchanged.

    Some proxies append the client's source port; keeping it would give every
    connection its own rate-limit key and never match a TRUSTED_PROXIES entry.
    """
    if hop.startswith("["):
        end = hop.find("]")
        if end > 1 and (end == len(hop) - 1 or (hop[end + 1] == ":" and _is_port(hop[end + 2:]))):
            return hop[1:end]
        return hop
    host, sep, port = hop.partition(":")
    if sep and host and _is_port(port):
        return host
    return hop


def get_client_ip(request: Request) -> str:
    """The client address, read from proxy headers only behind a trusted proxy.

    X-Forwarded-For is walked from the right (the entry the nearest proxy
    appended) past every trusted proxy, so a client cannot choose its address
    by sending its own header through the proxy.
    """
    direct_ip = request.client.host if request.client else "unknown"
    if direct_ip == "unknown" or not _is_trusted_proxy(direct_ip):
        return direct_ip
    for header in (settings.trusted_proxy_headers or "").split(","):
        value = request.headers.get(header.strip())
        if not value:
            continue
        hops = [_hop_address(hop.strip()) for hop in value.split(",") if hop.strip()]
        if not hops:
            continue
        for hop in reversed(hops):
            if not _is_trusted_proxy(hop):
                return hop
        return hops[0]
    return direct_ip


def client_network(address: str) -> str:
    """What one client can speak from: its IPv4 address, or its IPv6 /64.

    Whoever has one IPv6 address usually has all of its /64. Text that is not
    an address stands for itself.
    """
    try:
        addr = ipaddress.ip_address(address)
    except ValueError:
        return address
    if addr.version == 6:
        if addr.ipv4_mapped is None:
            return str(ipaddress.ip_network((addr, 64), strict=False))
        addr = addr.ipv4_mapped
    return str(addr)
