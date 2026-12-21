"""Who sent a request, over which scheme, and which host it names — resolved
once per request from the TCP peer and, when the peer is a trusted reverse
proxy, its X-Forwarded-For/-Proto/-Host headers.

Layer 5. Headers from any other peer are ignored: only a proxy listed in
MUSIC_SCOUT_TRUSTED_PROXIES may speak for the client.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from email.message import Message
from urllib.parse import urlparse

from music_scout.core.config import MusicScoutConfig
from music_scout.core.netaddr import (
    MAX_ADDRESS_TEXT,
    IpAddress,
    client_key,
    host_allowed,
    parse_ip,
    split_host,
)


def peer_is_trusted(peer: str, cfg: MusicScoutConfig) -> bool:
    """*peer* (a TCP peer address) is one of MUSIC_SCOUT_TRUSTED_PROXIES."""
    return _is_proxy(parse_ip(peer), cfg)


def _is_proxy(ip: IpAddress | None, cfg: MusicScoutConfig) -> bool:
    return ip is not None and any(ip in net for net in cfg.trusted_proxies)


def _forwarded(headers: Message, name: str) -> list[str]:
    """Header *name*'s comma-separated values across all its lines, in order
    (a proxy may append a line of its own instead of extending the last)."""
    return [v.strip() for line in headers.get_all(name) or [] for v in line.split(",") if v.strip()]


def _hop_address(hop: str) -> IpAddress | None:
    """An X-Forwarded-For hop as an address. Besides a bare address, proxies
    (IIS ARR, Azure) send ``ip:port``, ``[ipv6]`` and ``[ipv6]:port``."""
    if hop.startswith("["):
        inner, closed, rest = hop[1:].partition("]")
        port_ok = not rest or (rest.startswith(":") and _is_port(rest[1:]))
        if not closed or ":" not in inner or not port_ok:
            return None
        return parse_ip(inner)
    host, sep, port = hop.rpartition(":")
    if sep and ":" not in host and _is_port(port):  # IPv4:port; a bare IPv6 has several colons
        ip = parse_ip(host)
        return ip if isinstance(ip, ipaddress.IPv4Address) else None
    return parse_ip(hop)


def _is_port(text: str) -> bool:
    return text.isascii() and text.isdigit()


@dataclass(frozen=True)
class RequestIdentity:
    """The request's origin, as every check in the server sees it."""

    peer: str            # TCP peer address
    peer_trusted: bool   # the peer is a trusted reverse proxy
    client_ip: str       # the client: forwarded by a trusted proxy, else the peer
    client_key: str      # netaddr.client_key(client_ip): an IPv6 client is its /64
    https: bool          # TLS here, or X-Forwarded-Proto: https from a trusted proxy
    host: str            # the host the client addressed (X-Forwarded-Host, else Host)
    hosts_allowed: bool  # every host named is in MUSIC_SCOUT_ALLOWED_HOSTS (or no allowlist)

    @classmethod
    def resolve(
        cls, headers: Message, peer: str, *, tls: bool, cfg: MusicScoutConfig
    ) -> RequestIdentity:
        peer = (peer or "").strip()
        trusted = peer_is_trusted(peer, cfg)
        client_ip, after = _client_hop(headers, peer, trusted, cfg)
        https = tls or (
            trusted and _hop_value(_forwarded(headers, "X-Forwarded-Proto"), after).lower() == "https"
        )
        xfh = _forwarded(headers, "X-Forwarded-Host") if trusted else []
        host = _hop_value(xfh, after) or (headers.get("Host") or "").strip()
        return cls(
            peer=peer[:MAX_ADDRESS_TEXT],
            peer_trusted=trusted,
            client_ip=client_ip,
            client_key=client_key(client_ip),
            https=https,
            host=host,
            hosts_allowed=_hosts_allowed(headers, xfh, "https" if https else "http", cfg),
        )


def _client_hop(headers: Message, peer: str, trusted: bool, cfg: MusicScoutConfig) -> tuple[str, int]:
    """The client: the right-most X-Forwarded-For hop that is not itself a
    trusted proxy (else the peer), and how many trusted hops follow it. The walk
    stops at an unparsable hop, since nothing left of it can be trusted."""
    after = 0
    if trusted:
        for hop in reversed(_forwarded(headers, "X-Forwarded-For")):
            ip = _hop_address(hop)
            if ip is None:
                break
            if not _is_proxy(ip, cfg):
                return str(ip)[:MAX_ADDRESS_TEXT], after
            after += 1
    return peer[:MAX_ADDRESS_TEXT], after


def _hop_value(values: list[str], after: int) -> str:
    """The value of a forwarded header (X-Forwarded-Proto, -Host) that the
    proxy nearest the client added, *after* trusted hops from the right, as a
    proxy that appends lines its values up with X-Forwarded-For's hops. Proxies
    that overwrite the header leave fewer values; the oldest is then the
    nearest view of the client there is. Values further left came from the
    client and are never read."""
    if not values:
        return ""
    return values[-(after + 1)] if len(values) > after else values[0]


def _hosts_allowed(headers: Message, xfh: list[str], scheme: str, cfg: MusicScoutConfig) -> bool:
    """Every host the request names is allowed: its one Host header and each
    X-Forwarded-Host value a trusted proxy sent."""
    if not cfg.allowed_hosts:
        return True
    hosts = list(headers.get_all("Host") or [])
    if len(hosts) != 1:
        return False
    return all(host_allowed(split_host(h, scheme), cfg.allowed_hosts) for h in hosts + xfh)


def same_origin(headers: Message, who: RequestIdentity, *, allow_absent: bool = False) -> bool:
    """The request comes from a page of this site: Sec-Fetch-Site, else the
    scheme and host of Origin, else of Referer; with none of them,
    *allow_absent* decides."""
    scheme = "https" if who.https else "http"
    host = split_host(who.host, scheme)
    sfs = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sfs and sfs not in ("same-origin", "none"):
        return False
    for name in ("Origin", "Referer"):
        value = (headers.get(name) or "").strip()
        if value:
            try:
                parsed = urlparse(value)
            except ValueError:
                return False
            ps = parsed.scheme.lower()
            return ps == scheme and bool(host[0]) and split_host(parsed.netloc, ps) == host
    if sfs in ("same-origin", "none"):
        return True
    return allow_absent


__all__ = ["RequestIdentity", "peer_is_trusted", "same_origin"]
