"""Tests for the ChasquiDNS HTTP API."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from chasquidns.config import BrowserAuthConfig
from chasquidns.models import DnsRecord, HostReport, RecordType
from chasquidns.server.app import create_app

KEY = "test-key-123"
PROXY = ("10.89.0.2", 4321)
ISSUER = "https://id.example.com"


def _report() -> dict:
    return HostReport(
        host_id="host1",
        records=[DnsRecord(domain="app.example.com", record_type=RecordType.A, target="10.0.0.1")],
    ).model_dump(mode="json")


def _client(config, client: tuple[str, int] = ("10.0.50.3", 1234)) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app(config), client=client)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def _human(**overrides: str) -> dict[str, str]:
    headers = {
        "X-Auth-Kind": "human",
        "X-Auth-Issuer": ISSUER,
        "X-Auth-Subject": "subject-1",
        "X-Auth-Session": "session-1",
        "X-Auth-Groups": "admins,users",
        "Sec-Fetch-Site": "same-origin",
    }
    headers.update(overrides)
    return {k: v for k, v in headers.items() if v != "<omit>"}


@pytest.fixture
def browser_config(server_config):
    server_config.listen.trusted_proxies = ["10.89.0.2/32"]
    server_config.auth.browser = BrowserAuthConfig(issuer=ISSUER, allowed_groups=["admins"])
    return server_config


async def test_records_include_expiration_timestamp(server_config) -> None:
    async with _client(server_config) as client:
        response = await client.post("/api/v1/report", headers={"Authorization": f"Bearer {KEY}"}, json=_report())
        assert response.status_code == 200

        response = await client.get("/api/v1/records", headers={"Authorization": f"Bearer {KEY}"})

    assert response.status_code == 200
    records = response.json()
    assert len(records) == 1
    expires_at = datetime.fromisoformat(records[0]["expires_at"])
    remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
    assert 295 <= remaining <= 300


class TestBearerAuth:
    @pytest.mark.parametrize(
        "header",
        [None, "", f"Bearer {KEY}x", f"bearer {KEY}", f"Basic {KEY}", "Bearer ", KEY, f"Bearer  {KEY}"],
    )
    async def test_report_rejects_bad_credentials(self, server_config, header) -> None:
        headers = {} if header is None else {"Authorization": header}
        async with _client(server_config) as client:
            response = await client.post("/api/v1/report", headers=headers, json=_report())
        assert response.status_code == 401

    async def test_previous_key_is_accepted_during_rotation(self, server_config) -> None:
        server_config.auth.api_key = "new-key-456"
        server_config.auth.previous_api_keys = [KEY]
        async with _client(server_config) as client:
            old = await client.post("/api/v1/report", headers={"Authorization": f"Bearer {KEY}"}, json=_report())
            new = await client.post("/api/v1/report", headers={"Authorization": "Bearer new-key-456"}, json=_report())
            other = await client.post("/api/v1/report", headers={"Authorization": "Bearer other"}, json=_report())
        assert (old.status_code, new.status_code, other.status_code) == (200, 200, 401)

    @pytest.mark.parametrize("path", ["/api/v1/records", "/api/v1/hosts"])
    async def test_reads_need_credentials(self, server_config, path) -> None:
        async with _client(server_config) as client:
            anonymous = await client.get(path)
            authed = await client.get(path, headers={"Authorization": f"Bearer {KEY}"})
        assert anonymous.status_code == 401
        assert authed.status_code == 200

    async def test_health_stays_public(self, server_config) -> None:
        async with _client(server_config) as client:
            response = await client.get("/api/v1/health")
        assert response.status_code == 200


class TestBrowserAuth:
    @pytest.mark.parametrize("path", ["/api/v1/records", "/api/v1/hosts"])
    async def test_allowed_human_through_trusted_proxy_can_read(self, browser_config, path) -> None:
        async with _client(browser_config, PROXY) as client:
            response = await client.get(path, headers=_human())
        assert response.status_code == 200

    async def test_human_cannot_report(self, browser_config) -> None:
        async with _client(browser_config, PROXY) as client:
            response = await client.post("/api/v1/report", headers=_human(), json=_report())
        assert response.status_code == 401

    async def test_identity_headers_from_untrusted_peer_are_ignored(self, browser_config) -> None:
        async with _client(browser_config, ("10.0.50.3", 1234)) as client:
            response = await client.get("/api/v1/records", headers=_human(**{"X-Forwarded-For": "10.89.0.2"}))
        assert response.status_code == 401

    @pytest.mark.parametrize(
        "overrides",
        [
            {"X-Auth-Kind": "agent"},
            {"X-Auth-Issuer": "https://evil.example.com"},
            {"X-Auth-Subject": "<omit>"},
            {"X-Auth-Session": "<omit>"},
            {"X-Auth-Groups": "<omit>"},
            {"X-Auth-Groups": "users"},
            {"X-Auth-Groups": ""},
            {"X-Auth-Groups": "Admins"},
            {"X-Auth-Groups": "admins,bad group"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "<omit>"},
        ],
    )
    async def test_incomplete_or_unauthorized_identity_is_refused(self, browser_config, overrides) -> None:
        async with _client(browser_config, PROXY) as client:
            response = await client.get("/api/v1/records", headers=_human(**overrides))
        assert response.status_code == 401

    async def test_duplicate_identity_headers_are_refused(self, browser_config) -> None:
        headers = list(_human().items()) + [("X-Auth-Groups", "admins")]
        async with _client(browser_config, PROXY) as client:
            response = await client.get("/api/v1/records", headers=headers)
        assert response.status_code == 401

    async def test_bad_bearer_does_not_fall_back_to_browser_identity(self, browser_config) -> None:
        async with _client(browser_config, PROXY) as client:
            response = await client.get("/api/v1/records", headers=_human(Authorization="Bearer wrong"))
        assert response.status_code == 401

    async def test_empty_allowed_groups_admits_nobody(self, browser_config) -> None:
        browser_config.auth.browser.allowed_groups = []
        async with _client(browser_config, PROXY) as client:
            response = await client.get("/api/v1/records", headers=_human())
        assert response.status_code == 401

    async def test_without_browser_config_humans_are_refused(self, server_config) -> None:
        server_config.listen.trusted_proxies = ["10.89.0.2/32"]
        async with _client(server_config, PROXY) as client:
            response = await client.get("/api/v1/records", headers=_human())
        assert response.status_code == 401
