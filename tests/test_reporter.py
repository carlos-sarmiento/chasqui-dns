"""Tests for the async HTTP reporter."""

from __future__ import annotations

import httpx
import pytest
import respx

from chasquidns.config import DockerConfig, ServerTarget, SidecarConfig
from chasquidns.models import DnsRecord, RecordType
from chasquidns.sidecar.reporter import Reporter


@pytest.fixture
def config() -> SidecarConfig:
    return SidecarConfig(
        mode="sidecar",
        log_level="warning",
        host_id="test-host",
        docker=DockerConfig(socket="unix:///var/run/docker.sock", label_prefix="dns-sync."),
        servers=[
            ServerTarget(url="http://server1:8080", api_key="key1"),
            ServerTarget(url="http://server2:9090", api_key="key2"),
        ],
        heartbeat_interval=30,
    )


@pytest.fixture
def reporter(config: SidecarConfig) -> Reporter:
    return Reporter(config)


@pytest.fixture
def sample_records() -> list[DnsRecord]:
    return [
        DnsRecord(domain="app.example.com", record_type=RecordType.A, target="10.0.0.1", container_name="h/c"),
    ]


class TestReporter:
    @respx.mock
    async def test_sends_correct_post(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        route1 = respx.post("http://server1:8080/api/v1/report").mock(return_value=httpx.Response(200))
        route2 = respx.post("http://server2:9090/api/v1/report").mock(return_value=httpx.Response(200))

        await reporter.send_report(sample_records)

        assert route1.called
        assert route2.called

    @respx.mock
    async def test_bearer_auth_header(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        route = respx.post("http://server1:8080/api/v1/report").mock(return_value=httpx.Response(200))
        respx.post("http://server2:9090/api/v1/report").mock(return_value=httpx.Response(200))

        await reporter.send_report(sample_records)

        request = route.calls[0].request
        assert request.headers["authorization"] == "Bearer key1"

    @respx.mock
    async def test_sends_to_multiple_servers(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        route1 = respx.post("http://server1:8080/api/v1/report").mock(return_value=httpx.Response(200))
        route2 = respx.post("http://server2:9090/api/v1/report").mock(return_value=httpx.Response(200))

        await reporter.send_report(sample_records)

        assert route1.call_count == 1
        assert route2.call_count == 1

    @respx.mock
    async def test_server_error_doesnt_crash(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        respx.post("http://server1:8080/api/v1/report").mock(return_value=httpx.Response(500))
        respx.post("http://server2:9090/api/v1/report").mock(return_value=httpx.Response(200))

        # Should not raise
        await reporter.send_report(sample_records)

    @respx.mock
    async def test_connection_error_doesnt_crash(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        respx.post("http://server1:8080/api/v1/report").mock(side_effect=httpx.ConnectError("refused"))
        respx.post("http://server2:9090/api/v1/report").mock(return_value=httpx.Response(200))

        # Should not raise
        await reporter.send_report(sample_records)

    @respx.mock
    async def test_payload_contains_host_id(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        route = respx.post("http://server1:8080/api/v1/report").mock(return_value=httpx.Response(200))
        respx.post("http://server2:9090/api/v1/report").mock(return_value=httpx.Response(200))

        await reporter.send_report(sample_records)

        import json
        body = json.loads(route.calls[0].request.content)
        assert body["host_id"] == "test-host"
        assert len(body["records"]) == 1
        assert body["records"][0]["domain"] == "app.example.com"
