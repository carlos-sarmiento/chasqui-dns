"""Host name lookup for /api/v1/whoami — tells a sidecar which names point at it."""

from __future__ import annotations

import asyncio
import ipaddress
from pathlib import Path

from dnslib import DNSError, DNSRecord, QTYPE

from ..log import get_logger

log = get_logger("server.host_lookup")

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_PTR_TIMEOUT = 3


def client_ip(peer: str | None, forwarded_for: str | None, trusted_proxies: list[IPNetwork]) -> str | None:
    """Return the client's IP, following X-Forwarded-For only through trusted proxies.

    Hops are walked from the nearest one back; the first hop that is not a
    trusted proxy is the client. Returns None when a hop is not an IP.
    """
    hops = [h.strip() for h in forwarded_for.split(",")] if forwarded_for else []
    hops.append(peer or "")

    ip = None
    for hop in reversed(hops):
        ip = _parse_ip(hop)
        if ip is None:
            return None
        if not any(ip in network for network in trusted_proxies):
            return str(ip)
    # Every hop is a trusted proxy; the furthest one is the best answer.
    return str(ip) if ip is not None else None


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


async def lookup_host_names(ip: str) -> list[str]:
    """Return the PTR names for ip that resolve back to it, sorted."""
    ptr_names = await asyncio.to_thread(_query_ptr, ip)
    loop = asyncio.get_running_loop()
    confirmed: set[str] = set()
    for name in ptr_names:
        try:
            infos = await loop.getaddrinfo(name, None)
        except OSError:
            log.debug("PTR name does not resolve", ip=ip, name=name)
            continue
        if ip in {info[4][0] for info in infos}:
            confirmed.add(name)
        else:
            log.debug("PTR name resolves elsewhere", ip=ip, name=name)
    return sorted(confirmed)


def _query_ptr(ip: str) -> list[str]:
    """Query the system resolvers for every PTR record of ip.

    The C resolver returns a single PTR name per lookup, chosen arbitrarily
    when there are several, so ask the resolvers directly.
    """
    question = DNSRecord.question(ipaddress.ip_address(ip).reverse_pointer, "PTR")
    for nameserver in _nameservers():
        ipv6 = ":" in nameserver
        try:
            reply = DNSRecord.parse(question.send(nameserver, 53, timeout=_PTR_TIMEOUT, ipv6=ipv6))
            if reply.header.tc:
                reply = DNSRecord.parse(question.send(nameserver, 53, tcp=True, timeout=_PTR_TIMEOUT, ipv6=ipv6))
        except (OSError, DNSError) as e:
            log.warning("PTR query failed", ip=ip, nameserver=nameserver, error=str(e))
            continue
        return [str(rr.rdata).rstrip(".") for rr in reply.rr if rr.rtype == QTYPE.PTR]
    return []


def _nameservers(resolv_conf: str = "/etc/resolv.conf") -> list[str]:
    try:
        lines = Path(resolv_conf).read_text().splitlines()
    except OSError:
        return []
    return [line.split()[1] for line in lines if line.startswith("nameserver") and len(line.split()) > 1]
