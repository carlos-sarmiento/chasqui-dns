"""Docker socket watcher — discovers containers with dns-sync labels."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import docker
import docker.errors
import structlog

from ..models import DnsRecord, RecordSource, RecordType

log = structlog.get_logger(component="docker_watcher")

_POLL_INTERVAL = 1


class DockerWatcher:
    def __init__(
        self,
        socket_url: str,
        label_prefix: str,
        host_id: str,
        on_change: Callable[[list[DnsRecord]], Coroutine[Any, Any, None]],
    ) -> None:
        self._socket_url = socket_url
        self._prefix = label_prefix
        self._host_id = host_id
        self._on_change = on_change
        self._client: docker.DockerClient | None = None
        self._records: dict[str, list[DnsRecord]] = {}  # container_id → records
        self._stop_event = asyncio.Event()

    def _get_client(self) -> docker.DockerClient:
        if self._client is None:
            self._client = docker.DockerClient(base_url=self._socket_url)
        return self._client

    def _parse_container(self, container: Any) -> list[DnsRecord]:
        """Extract DNS records from a container's labels."""
        labels = container.labels or {}
        prefix = self._prefix

        # Filter dns-sync labels and strip prefix
        sync_labels = {
            k[len(prefix):]: v
            for k, v in labels.items()
            if k.startswith(prefix) and v
        }

        if not sync_labels:
            return []

        # Must be enabled and running
        if sync_labels.get("enable") != "true":
            return []

        if container.status != "running":
            return []

        # Check plugin-specific register toggles
        for key in ("dnsserver.register", "dns.register"):
            val = sync_labels.get(key)
            if val is not None and val.lower() == "false":
                return []

        # Domain lookup order: plugin-specific → generic → base
        domains_str = (
            sync_labels.get("dnsserver.domains")
            or sync_labels.get("dns.domains")
            or sync_labels.get("domains")
            or ""
        )

        if not domains_str.strip():
            log.warning("container has no domains", container=container.name)
            return []

        domains = [d.strip() for d in domains_str.split(",") if d.strip()]
        service_name = sync_labels.get("service_name", container.name)
        description = sync_labels.get("description", domains_str)
        container_name = f"{self._host_id}/{container.name}"

        records: list[DnsRecord] = []
        for domain in domains:
            record = DnsRecord(
                domain=domain,
                record_type=RecordType.CNAME,
                target=self._host_id,
                source=RecordSource.DOCKER,
                container_name=container_name,
                service_name=service_name,
                description=description,
                labels=sync_labels,
            )
            records.append(record)

        return records

    async def _scan(self) -> list[DnsRecord]:
        """Scan all running containers and return DNS records."""
        client = self._get_client()
        loop = asyncio.get_running_loop()
        containers = await loop.run_in_executor(
            None, lambda: client.containers.list(all=False)
        )

        new_records: dict[str, list[DnsRecord]] = {}
        for container in containers:
            records = self._parse_container(container)
            if records:
                new_records[container.id] = records

        self._records = new_records
        return [r for recs in self._records.values() for r in recs]

    def close(self) -> None:
        """Signal the watcher to stop."""
        self._stop_event.set()

    async def run(self) -> None:
        """Poll Docker for container changes."""
        all_records = await self._scan()
        log.info("initial scan complete", records=len(all_records))
        await self._on_change(all_records)

        prev_key = {(r.domain, r.target) for r in all_records}

        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=_POLL_INTERVAL
                )
                break  # stop requested
            except asyncio.TimeoutError:
                pass

            try:
                all_records = await self._scan()
            except Exception:
                log.exception("docker scan failed")
                continue

            # Only notify on change (compare domain+target pairs)
            key = {(r.domain, r.target) for r in all_records}
            if key != prev_key:
                log.info("containers changed", records=len(all_records))
                prev_key = key
                await self._on_change(all_records)
