"""Tests for the async HTTP reporter."""

from __future__ import annotations

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from chasquidns.config import DockerConfig, ServerTarget, SidecarConfig
from chasquidns.models import DnsRecord, RecordType
from chasquidns.sidecar.reporter import Reporter

ACK = httpx.Response(200, json={"status": "ok"})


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
        route1 = respx.post("http://server1:8080/api/v1/report").mock(return_value=ACK)
        route2 = respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        await reporter.send_report(sample_records)

        assert route1.called
        assert route2.called

    @respx.mock
    async def test_bearer_auth_header(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        route = respx.post("http://server1:8080/api/v1/report").mock(return_value=ACK)
        respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        await reporter.send_report(sample_records)

        request = route.calls[0].request
        assert request.headers["authorization"] == "Bearer key1"

    @respx.mock
    async def test_sends_to_multiple_servers(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        route1 = respx.post("http://server1:8080/api/v1/report").mock(return_value=ACK)
        route2 = respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        await reporter.send_report(sample_records)

        assert route1.call_count == 1
        assert route2.call_count == 1

    @respx.mock
    async def test_server_error_doesnt_crash(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        respx.post("http://server1:8080/api/v1/report").mock(return_value=httpx.Response(500))
        respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        # Should not raise
        await reporter.send_report(sample_records)

    @respx.mock
    async def test_connection_error_doesnt_crash(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        respx.post("http://server1:8080/api/v1/report").mock(side_effect=httpx.ConnectError("refused"))
        respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        # Should not raise
        await reporter.send_report(sample_records)

    @respx.mock
    async def test_payload_contains_host_id(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        route = respx.post("http://server1:8080/api/v1/report").mock(return_value=ACK)
        respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        await reporter.send_report(sample_records)

        import json
        body = json.loads(route.calls[0].request.content)
        assert body["host_id"] == "test-host"
        assert len(body["records"]) == 1
        assert body["records"][0]["domain"] == "app.example.com"

    @respx.mock
    async def test_acknowledged_report_is_sent(self, reporter: Reporter, sample_records: list[DnsRecord]) -> None:
        respx.post("http://server1:8080/api/v1/report").mock(return_value=ACK)
        respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        with capture_logs() as logs:
            await reporter.send_report(sample_records)

        assert [entry["event"] for entry in logs] == ["report sent", "report sent"]

    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(200),
            httpx.Response(200, json={"detail": "ok"}),
            httpx.Response(200, text="<html>sign in</html>"),
        ],
        ids=["empty", "other-json", "html"],
    )
    @respx.mock
    async def test_unacknowledged_200_is_rejected(
        self, reporter: Reporter, sample_records: list[DnsRecord], response: httpx.Response
    ) -> None:
        respx.post("http://server1:8080/api/v1/report").mock(return_value=response)
        respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        with capture_logs() as logs:
            await reporter.send_report(sample_records)

        events = {entry["server"]: entry for entry in logs}
        assert events["http://server1:8080"]["event"] == "report rejected"
        assert events["http://server1:8080"]["log_level"] == "warning"
        assert events["http://server2:9090"]["event"] == "report sent"

    @respx.mock
    async def test_returns_true_when_any_server_acknowledges(
        self, reporter: Reporter, sample_records: list[DnsRecord]
    ) -> None:
        respx.post("http://server1:8080/api/v1/report").mock(side_effect=httpx.ConnectError("refused"))
        respx.post("http://server2:9090/api/v1/report").mock(return_value=ACK)

        assert await reporter.send_report(sample_records) is True

    @respx.mock
    async def test_returns_false_when_no_server_acknowledges(
        self, reporter: Reporter, sample_records: list[DnsRecord]
    ) -> None:
        respx.post("http://server1:8080/api/v1/report").mock(side_effect=httpx.RemoteProtocolError("disconnected"))
        respx.post("http://server2:9090/api/v1/report").mock(return_value=httpx.Response(200))

        assert await reporter.send_report(sample_records) is False
