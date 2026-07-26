"""Tests for Docker watcher label parsing and container scanning."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chasquidns.models import RecordSource, RecordType
from chasquidns.sidecar.docker_watcher import DockerWatcher


def _make_container(
    name: str = "myapp",
    container_id: str = "abc123",
    status: str = "running",
    labels: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        id=container_id,
        status=status,
        labels=labels or {},
    )


@pytest.fixture
def watcher() -> DockerWatcher:
    return DockerWatcher(
        socket_url="unix:///var/run/docker.sock",
        label_prefix="dns-sync.",
        host_id="test-host",
        on_change=AsyncMock(),
    )


class TestParseContainer:
    def test_enabled_with_domains(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "app.example.com",
        })
        records = watcher._parse_container(c)
        assert len(records) == 1
        assert records[0].domain == "app.example.com"
        assert records[0].record_type == RecordType.CNAME
        assert records[0].target == "test-host"
        assert records[0].source == RecordSource.DOCKER

    def test_not_enabled(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={"dns-sync.domains": "app.example.com"})
        records = watcher._parse_container(c)
        assert records == []

    def test_enabled_false(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "false",
            "dns-sync.domains": "app.example.com",
        })
        records = watcher._parse_container(c)
        assert records == []

    def test_not_running(self, watcher: DockerWatcher) -> None:
        c = _make_container(status="exited", labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "app.example.com",
        })
        records = watcher._parse_container(c)
        assert records == []

    def test_no_labels(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={})
        records = watcher._parse_container(c)
        assert records == []

    def test_dnsserver_domains_priority(self, watcher: DockerWatcher) -> None:
        """dnsserver.domains takes priority over dns.domains and domains."""
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.dnsserver.domains": "priority.example.com",
            "dns-sync.dns.domains": "fallback.example.com",
            "dns-sync.domains": "base.example.com",
        })
        records = watcher._parse_container(c)
        assert len(records) == 1
        assert records[0].domain == "priority.example.com"

    def test_dns_domains_fallback(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.dns.domains": "fallback.example.com",
            "dns-sync.domains": "base.example.com",
        })
        records = watcher._parse_container(c)
        assert len(records) == 1
        assert records[0].domain == "fallback.example.com"

    def test_base_domains_fallback(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "base.example.com",
        })
        records = watcher._parse_container(c)
        assert len(records) == 1
        assert records[0].domain == "base.example.com"

    def test_multiple_comma_separated_domains(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "a.example.com, b.example.com, c.example.com",
        })
        records = watcher._parse_container(c)
        assert len(records) == 3
        domains = [r.domain for r in records]
        assert domains == ["a.example.com", "b.example.com", "c.example.com"]

    def test_wildcard_domain_is_preserved(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "*.example.com",
        })

        records = watcher._parse_container(c)

        assert len(records) == 1
        assert records[0].domain == "*.example.com"

    def test_no_domains_produces_no_records(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={"dns-sync.enable": "true"})
        records = watcher._parse_container(c)
        assert records == []

    def test_dnsserver_register_false_suppresses(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "app.example.com",
            "dns-sync.dnsserver.register": "false",
        })
        records = watcher._parse_container(c)
        assert records == []

    def test_dns_register_false_suppresses(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "app.example.com",
            "dns-sync.dns.register": "false",
        })
        records = watcher._parse_container(c)
        assert records == []

    def test_container_name_includes_host_id(self, watcher: DockerWatcher) -> None:
        c = _make_container(name="webapp", labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "app.example.com",
        })
        records = watcher._parse_container(c)
        assert records[0].container_name == "test-host/webapp"

    def test_custom_service_name(self, watcher: DockerWatcher) -> None:
        c = _make_container(labels={
            "dns-sync.enable": "true",
            "dns-sync.domains": "app.example.com",
            "dns-sync.service_name": "my-service",
        })
        records = watcher._parse_container(c)
        assert records[0].service_name == "my-service"
