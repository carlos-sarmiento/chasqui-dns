"""Shared fixtures for ChasquiDNS tests."""

from __future__ import annotations

import pytest

from chasquidns.config import (
    AuthConfig,
    DnsServerPluginConfig,
    DockerConfig,
    ListenConfig,
    PluginsConfig,
    ServerConfig,
    ServerTarget,
    SidecarConfig,
    StalenessConfig,
    ZoneFilePluginConfig,
)
from chasquidns.models import DnsRecord, HostReport, RecordSource, RecordType


@pytest.fixture
def dns_plugin_config() -> DnsServerPluginConfig:
    return DnsServerPluginConfig(
        port=15353,
        upstream_server_ip="8.8.8.8",
        upstream_server_port=53,
        forward_unmatched=True,
        rewritten_domains={},
        flatten_cnames=True,
        log_queries=False,
        upstream_cache_ttl=60,
    )


@pytest.fixture
def zone_plugin_config() -> ZoneFilePluginConfig:
    return ZoneFilePluginConfig(
        target_file="/tmp/test-zones.txt",
        allow_duplicates=True,
    )


@pytest.fixture
def plugins_config(dns_plugin_config: DnsServerPluginConfig) -> PluginsConfig:
    return PluginsConfig(dnsserver=dns_plugin_config)


@pytest.fixture
def server_config(plugins_config: PluginsConfig) -> ServerConfig:
    return ServerConfig(
        mode="server",
        log_level="warning",
        listen=ListenConfig(api_port=8080, api_bind="0.0.0.0"),
        auth=AuthConfig(api_key="test-key-123"),
        staleness=StalenessConfig(stale_after=90, remove_after=300),
        plugins=plugins_config,
    )


@pytest.fixture
def sidecar_config() -> SidecarConfig:
    return SidecarConfig(
        mode="sidecar",
        log_level="warning",
        host_id="test-host",
        docker=DockerConfig(socket="unix:///var/run/docker.sock", label_prefix="dns-sync."),
        servers=[ServerTarget(url="http://dns-server:8080", api_key="test-key-123")],
        heartbeat_interval=30,
    )


@pytest.fixture
def sample_a_record() -> DnsRecord:
    return DnsRecord(
        domain="app.example.com",
        record_type=RecordType.A,
        target="192.168.1.10",
        source=RecordSource.DOCKER,
        container_name="host1/myapp",
        service_name="myapp",
        description="My application",
    )


@pytest.fixture
def sample_cname_record() -> DnsRecord:
    return DnsRecord(
        domain="app.example.com",
        record_type=RecordType.CNAME,
        target="host1.internal",
        source=RecordSource.DOCKER,
        container_name="host1/myapp",
        service_name="myapp",
        description="My application",
    )


@pytest.fixture
def sample_host_report(sample_a_record: DnsRecord) -> HostReport:
    return HostReport(
        host_id="host1",
        host_ip="10.0.0.1",
        records=[sample_a_record],
    )


@pytest.fixture
def multi_record_report() -> HostReport:
    return HostReport(
        host_id="host2",
        host_ip="10.0.0.2",
        records=[
            DnsRecord(
                domain="web.example.com",
                record_type=RecordType.CNAME,
                target="host2",
                container_name="host2/web",
            ),
            DnsRecord(
                domain="api.example.com",
                record_type=RecordType.A,
                target="10.0.0.2",
                container_name="host2/api",
            ),
        ],
    )
