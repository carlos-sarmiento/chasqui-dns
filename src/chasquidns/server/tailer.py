"""Tail another chasqui-dns server — poll its records and replicate locally."""

from __future__ import annotations

import asyncio
import socket as _socket
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from ..config import TailingConfig
from ..log import get_logger
from ..models import DnsRecord, HostReport
from .record_store import RecordStore

log = get_logger("server.tailer")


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
        hostname = parsed.hostname
        if hostname and not hostname.replace(".", "").isdigit():
            try:
                self._resolved_ip = _socket.gethostbyname(hostname)
                log.info("tailer.resolved", hostname=hostname, ip=self._resolved_ip)
            except _socket.gaierror:
                log.warning("tailer.resolve_failed", hostname=hostname)

        # Monkey-patch: make httpx resolve this hostname to the pinned IP
        self._original_getaddrinfo = _socket.getaddrinfo
        self._hostname = hostname

        self._client = httpx.AsyncClient(timeout=15, verify=False)

    def _patched_getaddrinfo(self, host, port, *args, **kwargs):
        if self._resolved_ip and host == self._hostname:
            return self._original_getaddrinfo(self._resolved_ip, port, *args, **kwargs)
        return self._original_getaddrinfo(host, port, *args, **kwargs)

    async def start(self) -> None:
        log.info(
            "tailer started",
            url=self._config.url,
            interval=self._config.interval,
            host_id=self._config.host_id,
        )
        # Install patched resolver if we have a pinned IP
        if self._resolved_ip:
            _socket.getaddrinfo = self._patched_getaddrinfo
        while True:
            try:
                await self._poll()
            except Exception as e:
                log.error("tailer.poll_error", error=str(e))
            await asyncio.sleep(self._config.interval)

    async def _poll(self) -> None:
        url = f"{self._config.url.rstrip('/')}/api/v1/records"
        headers = {}
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"

        resp = await self._client.get(url, headers=headers)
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
