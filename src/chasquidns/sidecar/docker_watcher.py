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

    async def _scan_all(self) -> None:
        """Full scan of all containers."""
        client = self._get_client()
        loop = asyncio.get_running_loop()
        containers = await loop.run_in_executor(None, lambda: client.containers.list(all=False))

        self._records.clear()
        for container in containers:
            records = self._parse_container(container)
            if records:
                self._records[container.id] = records

        all_records = [r for recs in self._records.values() for r in recs]
        log.info("full scan complete", containers=len(containers), records=len(all_records))
        await self._on_change(all_records)

    async def _watch_events(self) -> None:
        """Watch Docker events for container start/stop/die.

        The Docker events generator is blocking — each next() call blocks until
        an event arrives. We run the blocking iteration in a thread executor to
        avoid freezing the asyncio event loop.
        """
        client = self._get_client()
        loop = asyncio.get_running_loop()

        events = await loop.run_in_executor(
            None,
            lambda: client.events(
                decode=True,
                filters={"type": "container", "event": ["start", "stop", "die"]},
            ),
        )

        while True:
            # Each next() on the generator blocks until a Docker event arrives.
            # Run it in an executor so the event loop stays responsive.
            event = await loop.run_in_executor(None, lambda: next(events, None))
            if event is None:
                log.warning("docker event stream ended")
                break

            action = event.get("Action", "")
            container_id = event.get("id", "")

            if action == "start":
                try:
                    container = await loop.run_in_executor(
                        None, lambda cid=container_id: client.containers.get(cid)
                    )
                    records = self._parse_container(container)
                    if records:
                        self._records[container_id] = records
                    else:
                        # Container started but has no dns-sync records — remove stale
                        self._records.pop(container_id, None)
                    log.info("container started", container=container.name, records=len(records))
                except docker.errors.NotFound:
                    continue
            elif action in ("stop", "die"):
                removed = self._records.pop(container_id, None)
                if removed:
                    log.info("container stopped", container_id=container_id[:12])

            all_records = [r for recs in self._records.values() for r in recs]
            await self._on_change(all_records)

    async def run(self) -> None:
        """Start with full scan, then watch events."""
        await self._scan_all()
        await self._watch_events()
