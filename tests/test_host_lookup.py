"""Tests for the server's whoami host name lookup."""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx
import pytest

from chasquidns.server import app as app_module
from chasquidns.server import host_lookup
from chasquidns.server.app import create_app
from chasquidns.server.host_lookup import client_ip, lookup_host_names

PROXY_NET = [ipaddress.ip_network("10.89.0.0/16")]


class TestClientIp:
    def test_uses_peer_without_trusted_proxies(self) -> None:
        assert client_ip("10.0.50.3", "10.0.50.99", []) == "10.0.50.3"

    def test_follows_forwarded_for_from_trusted_proxy(self) -> None:
        assert client_ip("10.89.0.2", "10.0.50.3", PROXY_NET) == "10.0.50.3"

    def test_ignores_hops_spoofed_before_the_trusted_proxy(self) -> None:
        # The client prepended 10.0.50.99; the proxy appended the real peer.
        assert client_ip("10.89.0.2", "10.0.50.99, 10.0.50.3", PROXY_NET) == "10.0.50.3"

    def test_untrusted_peer_ignores_forwarded_for(self) -> None:
        assert client_ip("10.0.50.3", "10.0.50.99", PROXY_NET) == "10.0.50.3"

    def test_unwraps_ipv4_mapped_addresses(self) -> None:
        assert client_ip("::ffff:10.0.50.3", None, []) == "10.0.50.3"

    def test_rejects_non_ip_hops(self) -> None:
        assert client_ip("testclient", None, []) is None
        assert client_ip("10.89.0.2", "unknown", PROXY_NET) is None


class TestLookupHostNames:
    async def test_keeps_names_that_resolve_back_to_the_ip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            host_lookup,
            "_query_ptr",
            lambda ip: [
                "devmachine.hosts.lan.example",
                "devhost.hosts.lan.example",
                "stale.hosts.lan.example",
                "gone.hosts.lan.example",
            ],
        )
        forward = {
            "devhost.hosts.lan.example": "10.0.50.3",
            "devmachine.hosts.lan.example": "10.0.50.3",
            "stale.hosts.lan.example": "10.0.50.42",
        }

        async def fake_getaddrinfo(host, port, *args, **kwargs):
            if host not in forward:
                raise socket.gaierror("not found")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (forward[host], 0))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_getaddrinfo)

        assert await lookup_host_names("10.0.50.3") == ["devhost.hosts.lan.example", "devmachine.hosts.lan.example"]

    def test_reads_nameservers_from_resolv_conf(self, tmp_path) -> None:
        resolv = tmp_path / "resolv.conf"
        resolv.write_text("# comment\nsearch hosts.lan.example\nnameserver 127.0.0.11\nnameserver 2600::1\n")
        assert host_lookup._nameservers(str(resolv)) == ["127.0.0.11", "2600::1"]


class TestWhoamiEndpoint:
    @pytest.fixture
    def lookups(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        seen: list[str] = []

        async def fake_lookup(ip: str) -> list[str]:
            seen.append(ip)
            return ["devhost.hosts.lan.example"] if ip == "10.0.50.3" else []

        monkeypatch.setattr(app_module, "lookup_host_names", fake_lookup)
        return seen

    async def _get(self, server_config, client: tuple[str, int], headers: dict[str, str]) -> httpx.Response:
        transport = httpx.ASGITransport(app=create_app(server_config), client=client)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            return await http.get("/api/v1/whoami", headers=headers)

    async def test_requires_auth(self, server_config, lookups) -> None:
        response = await self._get(server_config, ("10.0.50.3", 1234), {})
        assert response.status_code == 401
        assert lookups == []

    async def test_reports_names_for_the_peer(self, server_config, lookups) -> None:
        response = await self._get(server_config, ("10.0.50.3", 1234), {"Authorization": "Bearer test-key-123"})
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "ip": "10.0.50.3", "names": ["devhost.hosts.lan.example"]}

    async def test_follows_trusted_proxy(self, server_config, lookups) -> None:
        server_config.listen.trusted_proxies = ["10.89.0.0/16"]
        response = await self._get(
            server_config,
            ("10.89.0.2", 1234),
            {"Authorization": "Bearer test-key-123", "X-Forwarded-For": "10.0.50.3"},
        )
        assert response.json()["names"] == ["devhost.hosts.lan.example"]
        assert lookups == ["10.0.50.3"]

    async def test_untrusted_peer_cannot_claim_another_ip(self, server_config, lookups) -> None:
        response = await self._get(
            server_config,
            ("10.0.50.99", 1234),
            {"Authorization": "Bearer test-key-123", "X-Forwarded-For": "10.0.50.3"},
        )
        assert response.json()["names"] == []
        assert lookups == ["10.0.50.99"]
