"""Tests for the sidecar runner's report loop and exit behavior."""

from __future__ import annotations

import asyncio
import time

import pytest

from chasquidns.config import SidecarConfig
from chasquidns.models import DnsRecord
from chasquidns.sidecar import runner as runner_module
from chasquidns.sidecar.runner import HostIdChanged, ReportsUnacknowledged, SidecarRunner


def _make_sidecar_config(**overrides) -> SidecarConfig:
    base = {
        "mode": "sidecar",
        "log_level": "debug",
        "host_id": "test.hosts.lan.example",
        "docker": {"socket": "unix:///var/run/docker.sock", "label_prefix": "dns-sync."},
        "servers": [{"url": "https://server.hosts.lan.example:8080", "api_key": "test-key"}],
        # Zero makes every loop iteration an immediate heartbeat.
        "heartbeat_interval": 0,
        "report_ack_timeout": 60,
    }
    base.update(overrides)
    return SidecarConfig(**base)


class FakeReporter:
    """Answers each report with the next scripted acknowledgement."""

    def __init__(self, acks: list[bool], after: bool | None = None) -> None:
        self._acks = list(acks)
        self._after = after
        self.calls = 0
        self.exhausted = asyncio.Event()

    async def send_report(self, records: list[DnsRecord]) -> bool:
        self.calls += 1
        if self._acks:
            return self._acks.pop(0)
        self.exhausted.set()
        if self._after is None:
            await asyncio.Event().wait()
        await asyncio.sleep(0)
        return self._after

    async def close(self) -> None:
        pass


def _runner(reporter: FakeReporter, **overrides) -> SidecarRunner:
    runner = SidecarRunner(_make_sidecar_config(**overrides))
    runner._reporter = reporter  # type: ignore[assignment]
    return runner


async def _idle() -> None:
    await asyncio.Event().wait()


class TestReportLoop:
    async def test_exits_when_no_report_is_acknowledged_within_timeout(self) -> None:
        reporter = FakeReporter([], after=False)
        runner = _runner(reporter)
        runner._last_ack = time.monotonic() - 61

        with pytest.raises(ReportsUnacknowledged):
            await asyncio.wait_for(runner._report_loop(), timeout=1)
        assert reporter.calls == 1

    async def test_keeps_running_while_failures_are_within_timeout(self) -> None:
        reporter = FakeReporter([False, False, False])
        runner = _runner(reporter)

        loop = asyncio.create_task(runner._report_loop())
        await asyncio.wait_for(reporter.exhausted.wait(), timeout=1)

        assert not loop.done()
        loop.cancel()

    async def test_acknowledgement_resets_the_timeout(self) -> None:
        reporter = FakeReporter([True], after=False)
        runner = _runner(reporter)
        runner._last_ack = time.monotonic() - 61

        loop = asyncio.create_task(runner._report_loop())
        await asyncio.wait_for(reporter.exhausted.wait(), timeout=1)
        await asyncio.sleep(0.01)

        assert not loop.done()
        assert time.monotonic() - runner._last_ack < 60
        loop.cancel()


class TestRun:
    @pytest.fixture(autouse=True)
    def _no_config_watch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CHASQUI_CONFIG", "")

    async def test_returns_failure_when_reports_go_unacknowledged(self) -> None:
        runner = _runner(FakeReporter([], after=False))
        runner._docker_watcher.run = _idle  # type: ignore[method-assign]
        runner._last_ack = time.monotonic() - 61

        assert await asyncio.wait_for(runner.run(), timeout=5) == 1

    async def test_returns_success_when_stopped(self) -> None:
        runner = _runner(FakeReporter([]))
        runner._docker_watcher.run = _idle  # type: ignore[method-assign]

        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.01)
        runner.stop()

        assert await asyncio.wait_for(task, timeout=5) == 0


class TestHostIdCheck:
    def _runner(self, monkeypatch: pytest.MonkeyPatch, answers: list[list[str]]) -> SidecarRunner:
        async def fake_host_names(config: SidecarConfig) -> list[str]:
            return answers.pop(0) if answers else await asyncio.Event().wait()

        monkeypatch.setattr(runner_module, "host_names", fake_host_names)
        return SidecarRunner(
            _make_sidecar_config(host_domain="lan.example", host_id_check_interval=1),
            detect_host_id=True,
        )

    async def test_exits_when_host_id_no_longer_resolves_to_this_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        runner = self._runner(monkeypatch, [["renamed.hosts.lan.example"]])
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)

        with pytest.raises(HostIdChanged):
            await asyncio.wait_for(runner._host_id_check_loop(), timeout=1)

    async def test_keeps_running_while_host_id_is_among_the_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A server listing a second name, or none at all, is not a rename.
        runner = self._runner(
            monkeypatch,
            [["alias.hosts.lan.example", "test.hosts.lan.example"], []],
        )
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)

        loop = asyncio.create_task(runner._host_id_check_loop())
        await asyncio.wait({loop}, timeout=0.1)

        assert not loop.done()
        loop.cancel()

    async def test_config_reload_keeps_the_detected_host_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        runner = self._runner(monkeypatch, [])

        await runner._on_config_reload(_make_sidecar_config(host_id="auto", host_domain="lan.example"))

        assert runner._config.host_id == "test.hosts.lan.example"


_real_sleep = asyncio.sleep


async def _no_sleep(delay: float, *args, **kwargs) -> None:
    await _real_sleep(0)
