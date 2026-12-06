"""Address and host-name normalisation shared by the throttle, admission and
the web server's host checks.

Layer 0 — stdlib only. One place decides what "the same client" and "the same
host" mean, so the brute-force throttle, the per-client request slots and the
Host allowlist can never disagree.
"""
from __future__ import annotations

import ipaddress

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_DEFAULT_PORTS = {"http": "80", "https": "443"}
MAX_ADDRESS_TEXT = 64  # longest address text kept (client keys, request identity)

# Trusting any of these as a reverse proxy lets every host on a home or office
# LAN choose the client address the throttle and the audit trail see.
_PRIVATE_BLOCKS = tuple(
    ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_BROADEST_PROXY_PREFIX = {4: 16, 6: 48}  # one Docker network / one site


def parse_ip(raw: str) -> IpAddress | None:
    """*raw* as an address (an IPv4-mapped IPv6 address as its IPv4); None if
    it is not one."""
    try:
        ip = ipaddress.ip_address((raw or "").strip())
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def client_key(raw: str) -> str:
    """A client's identity for throttling and request slots: its IPv4 address,
    or its IPv6 /64 (the block one host can rotate through at will)."""
    ip = parse_ip(raw)
    if ip is None:
        return (raw or "")[:MAX_ADDRESS_TEXT]
    if isinstance(ip, ipaddress.IPv6Address):
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


def _is_ipv6(text: str) -> bool:
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def split_host(raw: str, scheme: str = "") -> tuple[str, str]:
    """``"Host.Example.:8080"`` → ``("host.example", "8080")``.

    ``"[::1]:80"`` → ``("::1", "80")``; bare text with several colons is an
    IPv6 literal with no port. A missing port is the *scheme*'s default (80,
    443), or "" with no scheme, so ``nas.lan`` and ``nas.lan:80`` compare
    equal over http. An IPv6 literal that does not parse as one, or anything
    but nothing or ``:<digits>`` after the host (or its ``]``), is no host:
    ``("", "")``, which ``host_allowed`` and an origin check match to nothing.
    """
    h = (raw or "").strip().lower()
    if h.startswith("["):
        host, bracket, rest = h[1:].partition("]")
        if not bracket or not _is_ipv6(host):
            return "", ""
    else:
        name, sep, tail = h.rpartition(":")
        host, rest = (h, "") if not sep or ":" in name else (name, sep + tail)
        if ":" in host and not _is_ipv6(host):
            return "", ""
    port = rest[1:]
    if rest and not (rest[0] == ":" and port.isascii() and port.isdigit()):
        return "", ""
    return host.rstrip("."), port or _DEFAULT_PORTS.get(scheme, "")


def host_allowed(host: tuple[str, str], allowed: tuple[tuple[str, str], ...]) -> bool:
    """*host* (``split_host`` with the request's scheme) against allowlist
    entries (``split_host`` without one): an entry without a port admits any.
    No host (empty or malformed) is allowed, even by a malformed entry."""
    name, port = host
    return bool(name) and any(
        name == a_name and (not a_port or a_port == port) for a_name, a_port in allowed
    )


def broad_networks(nets: tuple[IpNetwork, ...]) -> tuple[IpNetwork, ...]:
    """The networks in *nets* too wide to trust as a reverse proxy: any that
    covers a whole RFC 1918 block or is wider than /16 (IPv4) or /48 (IPv6).
    Loopback never is: only this host can send from it."""
    return tuple(
        net
        for net in nets
        if not net.is_loopback
        and (
            net.prefixlen < _BROADEST_PROXY_PREFIX[net.version]
            or (
                isinstance(net, ipaddress.IPv4Network)
                and any(b.subnet_of(net) for b in _PRIVATE_BLOCKS)
            )
        )
    )


__all__ = [
    "MAX_ADDRESS_TEXT",
    "IpAddress",
    "IpNetwork",
    "broad_networks",
    "client_key",
    "host_allowed",
    "parse_ip",
    "split_host",
]
