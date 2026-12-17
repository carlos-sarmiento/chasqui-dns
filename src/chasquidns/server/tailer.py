"""Tail another chasqui-dns server — poll its records and replicate locally."""

from __future__ import annotations

import asyncio
import ipaddress
import socket as _socket
import ssl
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from ..config import TailingConfig
from ..log import get_logger
from ..models import DnsRecord, HostReport
from .record_store import RecordStore

log = get_logger("server.tailer")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class Tailer:
    """Periodically fetch records from a remote chasqui-dns server."""

    def __init__(self, config: TailingConfig, store: RecordStore) -> None:
        self._config = config
        self._store = store
        self._resolved_ip: str | None = None

        # Pre-resolve hostname to avoid circular DNS dependency.
        # When chasqui IS the DNS server, it can't resolve its own tailing
        # target after startup. Resolve once and pin.
        parsed = urlparse(config.url)
        self._parsed = parsed
        hostname = parsed.hostname
        self._hostname = hostname
        if hostname and not _is_ip(hostname):
            try:
                self._resolved_ip = _socket.gethostbyname(hostname)
                log.info("tailer.resolved", hostname=hostname, ip=self._resolved_ip)
            except _socket.gaierror:
                log.warning("tailer.resolve_failed", hostname=hostname)

        # Certificates are always verified; ca_file replaces the system store.
        verify: ssl.SSLContext | bool = True
        if config.ca_file:
            verify = ssl.create_default_context(cafile=config.ca_file)
        self._client = httpx.AsyncClient(timeout=15, verify=verify)

    def _request_target(self) -> tuple[str, dict[str, str], dict[str, str]]:
        """Return the URL, extra headers and request extensions for a poll.

        A pinned IP replaces the host in the URL, while the Host header and the
        TLS server name (used for certificate verification) keep the original
        hostname. Only this client's requests are affected.
        """
        path = f"{self._parsed.path.rstrip('/')}/api/v1/records"
        if not self._resolved_ip or not self._hostname:
            return f"{self._config.url.rstrip('/')}/api/v1/records", {}, {}
        netloc = self._resolved_ip
        if self._parsed.port:
            netloc = f"{netloc}:{self._parsed.port}"
        url = f"{self._parsed.scheme}://{netloc}{path}"
        headers = {"Host": self._parsed.netloc.rpartition("@")[2]}
        extensions = {"sni_hostname": self._hostname} if self._parsed.scheme == "https" else {}
        return url, headers, extensions

    async def start(self) -> None:
        log.info(
            "tailer started",
            url=self._config.url,
            interval=self._config.interval,
            host_id=self._config.host_id,
        )
        while True:
            try:
                await self._poll()
            except Exception as e:
                log.error("tailer.poll_error", error=str(e))
            await asyncio.sleep(self._config.interval)

    async def _poll(self) -> None:
        url, headers, extensions = self._request_target()
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"

        resp = await self._client.get(url, headers=headers, extensions=extensions)
        resp.raise_for_status()

        raw_records = resp.json()
        records = [DnsRecord(**r) for r in raw_records]

        report = HostReport(
            host_id=self._config.host_id,
            timestamp=datetime.now(timezone.utc),
            records=records,
        )
        await self._store.update(report)
        log.debug("tailer.synced", records=len(records))
