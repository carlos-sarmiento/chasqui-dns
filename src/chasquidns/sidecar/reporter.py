"""Async HTTP reporter — pushes records to ChasquiDNS servers."""

from __future__ import annotations

import socket
from datetime import datetime, timezone

import httpx

from ..config import SidecarConfig
from ..log import get_logger
from ..models import DnsRecord, HostReport

log = get_logger("reporter")


class Reporter:
    def __init__(self, config: SidecarConfig) -> None:
        self._config = config
        self._client = httpx.AsyncClient(timeout=15)

    async def send_report(self, records: list[DnsRecord]) -> bool:
        """Send full record set to all configured servers.

        Returns whether at least one server acknowledged the report.
        """
        report = HostReport(
            host_id=self._config.host_id,
            host_ip=self._get_ip(),
            timestamp=datetime.now(timezone.utc),
            records=records,
        )
        payload = report.model_dump(mode="json")
        acknowledged = False

        for server in self._config.servers:
            url = f"{server.url.rstrip('/')}/api/v1/report"
            headers = {"Authorization": f"Bearer {server.api_key}"}
            try:
                resp = await self._client.post(url, json=payload, headers=headers)
                if _accepted(resp):
                    acknowledged = True
                    log.debug("report sent", server=server.url, records=len(records))
                elif resp.status_code == 200:
                    log.warning(
                        "report rejected",
                        server=server.url,
                        reason="200 response is not a ChasquiDNS acknowledgement",
                        body=resp.text[:200],
                    )
                else:
                    log.warning(
                        "report failed",
                        server=server.url,
                        status=resp.status_code,
                        body=resp.text[:200],
                    )
            except Exception as e:
                log.error("report error", server=server.url, error=str(e))
        return acknowledged

    def _get_ip(self) -> str:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return ""

    async def close(self) -> None:
        await self._client.aclose()


def _accepted(resp: httpx.Response) -> bool:
    """Whether a ChasquiDNS server, not just any HTTP 200, accepted the report.

    A proxy or catch-all site answering for the server's hostname can return an
    empty 200, which would otherwise look like a delivered report.
    """
    if resp.status_code != 200:
        return False
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") == "ok"
