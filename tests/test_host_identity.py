"""Tests for the sidecar's host_id detection."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from chasquidns.config import SidecarConfig
from chasquidns.sidecar.host_identity import HostIdUndetected, host_names, wait_for_host_id

SERVER_1 = "https://dns1.hosts.corp.example/chasqui"
SERVER_2 = "https://dns2.hosts.corp.example/chasqui"


def _config(**overrides) -> SidecarConfig:
    base = {
        "mode": "sidecar",
        "log_level": "debug",
        "host_id": "auto",
        "host_domain": "lan.example",
        "docker": {"socket": "unix:///var/run/docker.sock", "label_prefix": "dns-sync."},
        "servers": [
            {"url": SERVER_1, "api_key": "key"},
            {"url": SERVER_2, "api_key": "key"},
        ],
        "heartbeat_interval": 0,
    }
    base.update(overrides)
    return SidecarConfig(**base)


def _whoami(names: list[str], ip: str = "10.0.50.5") -> httpx.Response:
    return httpx.Response(200, json={"status": "ok", "ip": ip, "names": names})


class TestHostNames:
    @respx.mock
    async def test_keeps_only_names_in_host_domain(self) -> None:
        route = respx.get(f"{SERVER_1}/api/v1/whoami").mock(
            return_value=_whoami(["admin.docker1.corp.example", "docker1.hosts.lan.example"])
        )

        assert await host_names(_config()) == ["docker1.hosts.lan.example"]
        assert route.calls.last.request.headers["Authorization"] == "Bearer key"

    @respx.mock
    async def test_sorts_names_so_the_choice_is_stable(self) -> None:
        respx.get(f"{SERVER_1}/api/v1/whoami").mock(
            return_value=_whoami(["devmachine.hosts.lan.example", "DevHost.hosts.lan.example."])
        )

        assert await host_names(_config()) == ["devhost.hosts.lan.example", "devmachine.hosts.lan.example"]

    @respx.mock
    async def test_falls_through_servers_without_names(self) -> None:
        # A server proxied on this host sees a bridge address with no names.
        respx.get(f"{SERVER_1}/api/v1/whoami").mock(return_value=_whoami([], ip="10.89.0.1"))
        respx.get(f"{SERVER_2}/api/v1/whoami").mock(return_value=_whoami(["docker1.hosts.lan.example"]))

        assert await host_names(_config()) == ["docker1.hosts.lan.example"]

    @respx.mock
    async def test_falls_through_errors_and_non_chasqui_responses(self) -> None:
        respx.get(f"{SERVER_1}/api/v1/whoami").mock(return_value=httpx.Response(200, text=""))
        respx.get(f"{SERVER_2}/api/v1/whoami").mock(side_effect=httpx.ConnectError("refused"))

        assert await host_names(_config()) == []

    @respx.mock
    async def test_rejects_the_domain_itself_and_lookalike_domains(self) -> None:
        respx.get(f"{SERVER_1}/api/v1/whoami").mock(
            return_value=_whoami(["lan.example", "docker1.notlan.example"])
        )
        respx.get(f"{SERVER_2}/api/v1/whoami").mock(return_value=_whoami([]))

        assert await host_names(_config()) == []


class TestWaitForHostId:
    @respx.mock
    async def test_retries_until_a_name_is_found(self) -> None:
        respx.get(f"{SERVER_1}/api/v1/whoami").mock(
            side_effect=[_whoami([]), _whoami(["docker1.hosts.lan.example"])]
        )
        respx.get(f"{SERVER_2}/api/v1/whoami").mock(return_value=_whoami([]))

        host_id = await asyncio.wait_for(wait_for_host_id(_config(), asyncio.Event()), timeout=1)

        assert host_id == "docker1.hosts.lan.example"

    @respx.mock
    async def test_gives_up_when_the_budget_runs_out_between_lookups(self) -> None:
        # Through a public resolver the servers' names may point somewhere that
        # drops the connection; only a fresh container gets the LAN resolver.
        respx.get(f"{SERVER_1}/api/v1/whoami").mock(side_effect=httpx.RemoteProtocolError("disconnected"))
        respx.get(f"{SERVER_2}/api/v1/whoami").mock(side_effect=httpx.RemoteProtocolError("disconnected"))
        config = _config(report_ack_timeout=1, heartbeat_interval=30)
        loop = asyncio.get_running_loop()

        started = loop.time()
        with pytest.raises(HostIdUndetected):
            await asyncio.wait_for(wait_for_host_id(config, asyncio.Event()), timeout=3)

        # The heartbeat wait is cut short and no second lookup starts.
        assert loop.time() - started < 2
        assert respx.calls.call_count == 2

    @respx.mock
    async def test_gives_up_during_a_slow_lookup(self) -> None:
        async def hang(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(10)
            return _whoami(["docker1.hosts.lan.example"])

        respx.get(f"{SERVER_1}/api/v1/whoami").mock(side_effect=hang)
        loop = asyncio.get_running_loop()

        started = loop.time()
        with pytest.raises(HostIdUndetected):
            await asyncio.wait_for(wait_for_host_id(_config(report_ack_timeout=1), asyncio.Event()), timeout=3)

        assert loop.time() - started < 2

    @respx.mock
    async def test_returns_none_when_stopped(self) -> None:
        respx.get(f"{SERVER_1}/api/v1/whoami").mock(return_value=_whoami([]))
        respx.get(f"{SERVER_2}/api/v1/whoami").mock(return_value=_whoami([]))
        stop = asyncio.Event()

        task = asyncio.create_task(wait_for_host_id(_config(heartbeat_interval=30), stop))
        await asyncio.sleep(0.05)
        stop.set()

        assert await asyncio.wait_for(task, timeout=1) is None
