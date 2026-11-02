"""Sidecar orchestrator — coordinates Docker watcher, config watcher, and reporter."""

from __future__ import annotations

import asyncio
import os
import time

from ..config import HOST_ID_AUTO, SidecarConfig, StaticRecord
from ..log import get_logger
from ..models import DnsRecord, RecordSource, RecordType
from .config_watcher import ConfigWatcher
from .docker_watcher import DockerWatcher
from .host_identity import host_names
from .reporter import Reporter

log = get_logger("sidecar.runner")


class ReportsUnacknowledged(RuntimeError):
    """No server has acknowledged a report within report_ack_timeout."""


class HostIdChanged(RuntimeError):
    """The auto-detected host_id no longer resolves to this host."""


class SidecarRunner:
    def __init__(self, config: SidecarConfig, detect_host_id: bool = False) -> None:
        """Run a sidecar whose config.host_id is already resolved.

        detect_host_id marks config.host_id as auto-detected, so it is
        rechecked every host_id_check_interval.
        """
        self._config = config
        self._detect_host_id = detect_host_id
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
        self._last_ack = time.monotonic()

    def _load_static_records(self) -> list[DnsRecord]:
        records: list[DnsRecord] = []

        # Load from inline config
        if self._config.static_records:
            for sr in self._config.static_records:
                rec = self._static_record_to_dns(sr)
                if rec:
                    records.append(rec)
            log.info("loaded inline static records", count=len(records))

        # Load from directory
        if self._config.static_records_dir:
            dir_records = self._load_static_records_dir()
            records.extend(dir_records)

        if records:
            log.info("total static records loaded", count=len(records), domains=[r.domain for r in records])
        else:
            log.debug("no static records configured")

        return records

    def _load_static_records_dir(self) -> list[DnsRecord]:
        """Load static records from all YAML files in the configured directory."""
        from pathlib import Path
        import yaml

        records: list[DnsRecord] = []
        dir_path = Path(self._config.static_records_dir)

        if not dir_path.is_dir():
            log.error("static_records_dir does not exist or is not a directory", path=str(dir_path))
            return records

        for yaml_file in sorted(dir_path.glob("*.yml")) + sorted(dir_path.glob("*.yaml")):
            try:
                with open(yaml_file) as f:
                    data = yaml.safe_load(f)
            except Exception as e:
                log.error("failed to parse static records file", file=str(yaml_file), error=str(e))
                continue

            if data is None:
                continue

            # Normalize: single object → list
            if isinstance(data, dict):
                entries = [data]
            elif isinstance(data, list):
                entries = data
            else:
                log.error("unexpected format in static records file — expected object or list", file=str(yaml_file))
                continue

            for entry in entries:
                try:
                    sr = StaticRecord(**entry)
                except Exception as e:
                    log.error("invalid static record entry", file=str(yaml_file), entry=entry, error=str(e))
                    continue
                rec = self._static_record_to_dns(sr)
                if rec:
                    records.append(rec)

        log.info("loaded static records from directory", path=str(dir_path), count=len(records))
        return records

    def _static_record_to_dns(self, sr: "StaticRecord") -> DnsRecord | None:
        """Convert a StaticRecord config to a DnsRecord, resolving target if needed."""
        target = self._resolve_static_target(sr)
        if target is None:
            return None
        return DnsRecord(
            domain=sr.domain,
            record_type=RecordType(sr.record_type),
            target=target,
            source=RecordSource.CONFIG,
            description=sr.description,
        )

    def _resolve_static_target(self, sr: "StaticRecord") -> str | None:
        """Resolve target for a static record — defaults to host_id for CNAME, host IP for A."""
        if sr.target:
            return sr.target
        rt = RecordType(sr.record_type)
        if rt == RecordType.A:
            return self._get_host_ip()
        return self._config.host_id

    def _get_host_ip(self) -> str | None:
        """Get this host's IP address using the first configured server as probe target."""
        import socket
        from urllib.parse import urlparse

        if not self._config.servers:
            log.error("no servers configured — cannot detect host IP for static A record")
            return None

        parsed = urlparse(self._config.servers[0].url)
        if not parsed.hostname:
            log.error("cannot parse hostname from server URL", url=self._config.servers[0].url)
            return None

        try:
            probe_host = socket.gethostbyname(parsed.hostname)
        except OSError as e:
            log.error("failed to resolve server hostname — skipping static A record", hostname=parsed.hostname, error=str(e))
            return None

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe_host, 53))
                return s.getsockname()[0]
        except OSError as e:
            log.error("failed to detect host IP — skipping static A record", probe=probe_host, error=str(e))
            return None

    async def _on_docker_change(self, records: list[DnsRecord]) -> None:
        self._docker_records = records
        self._change_event.set()

    async def _on_config_reload(self, config: SidecarConfig) -> None:
        log.info("config reloaded, updating static records")
        if config.host_id == HOST_ID_AUTO:
            config = config.model_copy(update={"host_id": self._config.host_id})
        self._config = config
        self._static_records = self._load_static_records()
        self._change_event.set()

    def _all_records(self) -> list[DnsRecord]:
        records = self._docker_records + self._static_records
        valid = []
        for r in records:
            if r.has_bare_hostname_target():
                log.warning(
                    "misconfiguration: CNAME target is a bare hostname, skipping",
                    domain=r.domain,
                    target=r.target,
                    source=r.source.value,
                )
            else:
                valid.append(r)
        return valid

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
            log.debug("sending report", total=len(records), docker=len(self._docker_records), static=len(self._static_records))
            if await self._reporter.send_report(records):
                self._last_ack = time.monotonic()
                continue

            # When every server rejects or is unreachable, the cause is often
            # this container's networking, e.g. Docker falling back to public
            # DNS because it started before the host resolver was configured.
            # Exiting lets the restart policy start it again with fresh DNS.
            unacknowledged = time.monotonic() - self._last_ack
            if unacknowledged >= self._config.report_ack_timeout:
                raise ReportsUnacknowledged(
                    f"no server acknowledged a report for {unacknowledged:.0f}s"
                )

    async def _host_id_check_loop(self) -> None:
        """Exit once the servers stop resolving this host to its host_id.

        A host renamed after the sidecar started keeps reporting under the
        old name until the restart policy starts it again under the new one.
        Lookups that find no names are ignored, since servers can be briefly
        unreachable.
        """
        while True:
            await asyncio.sleep(self._config.host_id_check_interval)
            names = await host_names(self._config)
            if names and self._config.host_id not in names:
                raise HostIdChanged(
                    f"host_id {self._config.host_id} no longer resolves to this host; servers report {names}"
                )

    def stop(self) -> None:
        """Request graceful shutdown."""
        self._stop_event.set()
        self._docker_watcher.close()

    async def run(self) -> int:
        """Run until stopped; return the process exit code."""
        log.info("sidecar starting", host_id=self._config.host_id)

        tasks = [
            asyncio.create_task(self._docker_watcher.run()),
            asyncio.create_task(self._report_loop()),
        ]
        if self._detect_host_id:
            tasks.append(asyncio.create_task(self._host_id_check_loop()))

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
        exit_code = 0 if stop_task in done else 1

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
        stop_task.cancel()
        return exit_code
