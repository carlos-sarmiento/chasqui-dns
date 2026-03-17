"""Sidecar orchestrator — coordinates Docker watcher, config watcher, and reporter."""

from __future__ import annotations

import asyncio
import os

from ..config import SidecarConfig
from ..log import get_logger
from ..models import DnsRecord, RecordSource, RecordType
from .config_watcher import ConfigWatcher
from .docker_watcher import DockerWatcher
from .reporter import Reporter

log = get_logger("sidecar.runner")


class SidecarRunner:
    def __init__(self, config: SidecarConfig) -> None:
        self._config = config
        self._docker_records: list[DnsRecord] = []
        self._static_records: list[DnsRecord] = self._load_static_records()
        self._reporter = Reporter(config)
        self._docker_watcher = DockerWatcher(
            socket_url=config.docker.socket,
            label_prefix=config.docker.label_prefix,
            host_id=config.host_id,
            on_change=self._on_docker_change,
        )
        self._config_watcher = ConfigWatcher(
            on_change=self._on_config_reload,
        )
        self._change_event = asyncio.Event()
        self._stop_event = asyncio.Event()

    def _load_static_records(self) -> list[DnsRecord]:
        if not self._config.static_records:
            return []
        return [
            DnsRecord(
                domain=sr.domain,
                record_type=RecordType(sr.record_type),
                target=sr.target,
                source=RecordSource.CONFIG,
                description=sr.description,
            )
            for sr in self._config.static_records
        ]

    async def _on_docker_change(self, records: list[DnsRecord]) -> None:
        self._docker_records = records
        self._change_event.set()

    async def _on_config_reload(self, config: SidecarConfig) -> None:
        log.info("config reloaded, updating static records")
        self._config = config
        self._static_records = self._load_static_records()
        self._change_event.set()

    def _all_records(self) -> list[DnsRecord]:
        return self._docker_records + self._static_records

    async def _report_loop(self) -> None:
        """Send reports on change or periodic heartbeat."""
        while True:
            try:
                await asyncio.wait_for(
                    self._change_event.wait(),
                    timeout=self._config.heartbeat_interval,
                )
                self._change_event.clear()
            except asyncio.TimeoutError:
                pass  # heartbeat

            records = self._all_records()
            await self._reporter.send_report(records)

    def stop(self) -> None:
        """Request graceful shutdown."""
        self._stop_event.set()
        self._docker_watcher.close()

    async def run(self) -> None:
        log.info("sidecar starting", host_id=self._config.host_id)

        tasks = [
            asyncio.create_task(self._docker_watcher.run()),
            asyncio.create_task(self._report_loop()),
        ]

        config_path = os.environ.get("CHASQUI_CONFIG", "config.yml")
        if config_path:
            tasks.append(
                asyncio.create_task(
                    self._config_watcher.watch(config_path, self._config)
                )
            )

        # Wait until stop is requested or a task fails
        stop_task = asyncio.create_task(self._stop_event.wait())
        all_tasks = tasks + [stop_task]
        done, _ = await asyncio.wait(all_tasks, return_when=asyncio.FIRST_COMPLETED)

        for t in done:
            if t is not stop_task and t.exception() is not None:
                log.error(
                    "task failed, triggering shutdown",
                    task=t.get_name(),
                    error=str(t.exception()),
                    exc_info=t.exception(),
                )

        log.info("sidecar shutting down")
        self._docker_watcher.close()
        for t in tasks:
            t.cancel()
        await asyncio.wait(tasks, timeout=3)
        try:
            await asyncio.wait_for(self._reporter.close(), timeout=2)
        except (asyncio.TimeoutError, Exception):
            pass
