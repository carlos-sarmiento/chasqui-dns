"""Tests for configuration loading and validation."""

from __future__ import annotations

import pytest
import yaml

from chasquidns.config import (
    AuthConfig,
    DnsServerPluginConfig,
    ListenConfig,
    PluginsConfig,
    ServerConfig,
    ServerTarget,
    SidecarConfig,
    StalenessConfig,
    DockerConfig,
    ZoneFilePluginConfig,
    load_config,
)


class TestServerConfig:
    def test_valid_server_config(self, server_config: ServerConfig) -> None:
        assert server_config.mode == "server"
        assert server_config.listen.api_port == 8080
        assert server_config.auth.api_key == "test-key-123"
        assert server_config.staleness.stale_after == 90
        assert server_config.plugins.dnsserver is not None

    def test_missing_mode(self) -> None:
        with pytest.raises(Exception):
            ServerConfig(
                log_level="info",
                listen=ListenConfig(api_port=8080, api_bind="0.0.0.0"),
                auth=AuthConfig(api_key="k"),
                staleness=StalenessConfig(stale_after=90, remove_after=300),
                plugins=PluginsConfig(
                    dnsserver=DnsServerPluginConfig(
                        port=53, upstream_server_ip="8.8.8.8", upstream_server_port=53,
                        forward_unmatched=True, rewritten_domains={}, flatten_cnames=True, log_queries=False,
                    )
                ),
            )  # type: ignore[call-arg]

    def test_missing_listen(self) -> None:
        with pytest.raises(Exception):
            ServerConfig(
                mode="server",
                log_level="info",
                auth=AuthConfig(api_key="k"),
                staleness=StalenessConfig(stale_after=90, remove_after=300),
                plugins=PluginsConfig(
                    dnsserver=DnsServerPluginConfig(
                        port=53, upstream_server_ip="8.8.8.8", upstream_server_port=53,
                        forward_unmatched=True, rewritten_domains={}, flatten_cnames=True, log_queries=False,
                    )
                ),
            )  # type: ignore[call-arg]

    def test_missing_auth(self) -> None:
        with pytest.raises(Exception):
            ServerConfig(
                mode="server",
                log_level="info",
                listen=ListenConfig(api_port=8080, api_bind="0.0.0.0"),
                staleness=StalenessConfig(stale_after=90, remove_after=300),
                plugins=PluginsConfig(
                    dnsserver=DnsServerPluginConfig(
                        port=53, upstream_server_ip="8.8.8.8", upstream_server_port=53,
                        forward_unmatched=True, rewritten_domains={}, flatten_cnames=True, log_queries=False,
                    )
                ),
            )  # type: ignore[call-arg]

    def test_missing_staleness(self) -> None:
        with pytest.raises(Exception):
            ServerConfig(
                mode="server",
                log_level="info",
                listen=ListenConfig(api_port=8080, api_bind="0.0.0.0"),
                auth=AuthConfig(api_key="k"),
                plugins=PluginsConfig(
                    dnsserver=DnsServerPluginConfig(
                        port=53, upstream_server_ip="8.8.8.8", upstream_server_port=53,
                        forward_unmatched=True, rewritten_domains={}, flatten_cnames=True, log_queries=False,
                    )
                ),
            )  # type: ignore[call-arg]

    def test_missing_plugins(self) -> None:
        with pytest.raises(Exception):
            ServerConfig(
                mode="server",
                log_level="info",
                listen=ListenConfig(api_port=8080, api_bind="0.0.0.0"),
                auth=AuthConfig(api_key="k"),
                staleness=StalenessConfig(stale_after=90, remove_after=300),
            )  # type: ignore[call-arg]

    def test_no_plugins_configured(self) -> None:
        with pytest.raises(ValueError, match="At least one plugin"):
            PluginsConfig()

    def test_server_with_zone_file_plugin(self) -> None:
        cfg = ServerConfig(
            mode="server",
            log_level="info",
            listen=ListenConfig(api_port=8080, api_bind="0.0.0.0"),
            auth=AuthConfig(api_key="k"),
            staleness=StalenessConfig(stale_after=90, remove_after=300),
            plugins=PluginsConfig(
                dns_zone_file=ZoneFilePluginConfig(target_file="/tmp/z.txt", allow_duplicates=False),
            ),
        )
        assert cfg.plugins.dns_zone_file is not None
        assert cfg.plugins.dnsserver is None


class TestSidecarConfig:
    def test_valid_sidecar_config(self, sidecar_config: SidecarConfig) -> None:
        assert sidecar_config.mode == "sidecar"
        assert sidecar_config.host_id == "test-host"
        assert len(sidecar_config.servers) == 1
        assert sidecar_config.docker.label_prefix == "dns-sync."

    def test_missing_servers(self) -> None:
        with pytest.raises(ValueError, match="At least one server"):
            SidecarConfig(
                mode="sidecar",
                log_level="info",
                host_id="h",
                docker=DockerConfig(socket="unix:///var/run/docker.sock", label_prefix="dns-sync."),
                servers=[],
                heartbeat_interval=30,
            )

    def test_missing_host_id(self) -> None:
        with pytest.raises(Exception):
            SidecarConfig(
                mode="sidecar",
                log_level="info",
                docker=DockerConfig(socket="unix:///var/run/docker.sock", label_prefix="dns-sync."),
                servers=[ServerTarget(url="http://s:8080", api_key="k")],
                heartbeat_interval=30,
            )  # type: ignore[call-arg]

    def test_missing_docker(self) -> None:
        with pytest.raises(Exception):
            SidecarConfig(
                mode="sidecar",
                log_level="info",
                host_id="h",
                servers=[ServerTarget(url="http://s:8080", api_key="k")],
                heartbeat_interval=30,
            )  # type: ignore[call-arg]


class TestLoadConfig:
    def test_load_server_config_from_file(self, tmp_path) -> None:
        cfg = {
            "mode": "server",
            "log_level": "info",
            "listen": {"api_port": 9090, "api_bind": "127.0.0.1"},
            "auth": {"api_key": "file-key"},
            "staleness": {"stale_after": 60, "remove_after": 120},
            "plugins": {
                "dnsserver": {
                    "port": 5353,
                    "upstream_server_ip": "1.1.1.1",
                    "upstream_server_port": 53,
                    "forward_unmatched": False,
                    "rewritten_domains": {},
                    "flatten_cnames": False,
                    "log_queries": True,
                }
            },
        }
        f = tmp_path / "config.yml"
        f.write_text(yaml.dump(cfg))
        result = load_config(f)
        assert isinstance(result, ServerConfig)
        assert result.listen.api_port == 9090
        assert result.auth.api_key == "file-key"

    def test_load_sidecar_config_from_file(self, tmp_path) -> None:
        cfg = {
            "mode": "sidecar",
            "log_level": "debug",
            "host_id": "yaml-host",
            "docker": {"socket": "unix:///var/run/docker.sock", "label_prefix": "dns."},
            "servers": [{"url": "http://srv:8080", "api_key": "yaml-key"}],
            "heartbeat_interval": 15,
        }
        f = tmp_path / "config.yml"
        f.write_text(yaml.dump(cfg))
        result = load_config(f)
        assert isinstance(result, SidecarConfig)
        assert result.host_id == "yaml-host"

    def test_load_config_missing_file(self, tmp_path) -> None:
        with pytest.raises(SystemExit):
            load_config(tmp_path / "nonexistent.yml")

    def test_load_config_invalid_mode(self, tmp_path) -> None:
        f = tmp_path / "config.yml"
        f.write_text(yaml.dump({"mode": "banana"}))
        with pytest.raises(SystemExit):
            load_config(f)
