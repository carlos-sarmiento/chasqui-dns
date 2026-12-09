"""Host identity detection — asks the servers which names resolve to this host."""

from __future__ import annotations

import asyncio
from time import monotonic

import httpx

from ..config import SidecarConfig
from ..log import get_logger

log = get_logger("sidecar.host_identity")


async def host_names(config: SidecarConfig) -> list[str]:
    """Return this host's names in host_domain, sorted, from the first server that knows any.

    Each server reverse-resolves the IP it sees this sidecar connect from. A
    server reached through a proxy on this same host sees a Docker bridge
    address instead, which has no names, so the next server is tried.
    """
    assert config.host_domain is not None
    async with httpx.AsyncClient(timeout=15) as client:
        for server in config.servers:
            url = f"{server.url.rstrip('/')}/api/v1/whoami"
            headers = {"Authorization": f"Bearer {server.api_key}"}
            try:
                resp = await client.get(url, headers=headers)
            except Exception as e:
                log.warning("whoami error", server=server.url, error=str(e))
                continue
            reported = _reported_names(resp)
            if reported is None:
                log.warning("whoami failed", server=server.url, status=resp.status_code, body=resp.text[:200])
                continue
            names = sorted({n.lower().rstrip(".") for n in reported if _in_domain(n, config.host_domain)})
            if names:
                return names
            log.warning(
                "whoami returned no names in host_domain",
                server=server.url,
                host_domain=config.host_domain,
                ip=resp.json().get("ip"),
                names=reported,
            )
    return []


class HostIdUndetected(RuntimeError):
    """No server named this host within report_ack_timeout."""


async def wait_for_host_id(config: SidecarConfig, stop_event: asyncio.Event) -> str | None:
    """Detect this host's host_id, retrying every heartbeat until found.

    Several names can point at one host; any of them serves as a CNAME
    target, so the first in sorted order is used to keep the choice stable
    across restarts. Returns None if stop_event is set first.

    Raises HostIdUndetected after report_ack_timeout without a name, for the
    same reason the runner exits on unacknowledged reports: the cause is
    often this container's networking, e.g. Docker falling back to public
    DNS after the host lost its DHCP lease, and only a restart gives the
    container fresh DNS.
    """
    deadline = monotonic() + config.report_ack_timeout
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _undetected(config)
            lookup = asyncio.create_task(host_names(config))
            await asyncio.wait({lookup, stop_task}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if stop_task.done():
                lookup.cancel()
                return None
            if not lookup.done():
                lookup.cancel()
                raise _undetected(config)
            names = lookup.result()
            if names:
                log.info("detected host_id", host_id=names[0], names=names)
                return names[0]
            log.error(
                "could not detect host_id — no server resolved this host to a name in host_domain",
                host_domain=config.host_domain,
                retry_in=config.heartbeat_interval,
            )
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _undetected(config)
            await asyncio.wait({stop_task}, timeout=min(config.heartbeat_interval, remaining))
            if stop_task.done():
                return None
    finally:
        stop_task.cancel()


def _undetected(config: SidecarConfig) -> HostIdUndetected:
    return HostIdUndetected(
        f"no server resolved this host to a name in {config.host_domain} for {config.report_ack_timeout}s"
    )


def _reported_names(resp: httpx.Response) -> list[str] | None:
    if resp.status_code != 200:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("status") != "ok":
        return None
    names = body.get("names")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return None
    return names


def _in_domain(name: str, domain: str) -> bool:
    return name.lower().rstrip(".").endswith("." + domain.lower().strip("."))
