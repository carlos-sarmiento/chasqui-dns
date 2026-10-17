"""Configuration loading and validation for ChasquiDNS.

Design principle: NO DEFAULTS. Every field must be explicitly configured.
If config is incomplete, the system fails to start with a clear error.
"""

from __future__ import annotations

import ipaddress
import os
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


# ── Server config ──────────────────────────────────────────────────


class ListenConfig(BaseModel):
    api_port: int
    api_bind: str


class AuthConfig(BaseModel):
    api_key: str


class StalenessConfig(BaseModel):
    stale_after: int
    remove_after: int


class DnsServerPluginConfig(BaseModel):
    port: int
    upstream_server_ip: str
    upstream_server_port: int
    forward_unmatched: bool
    rewritten_domains: dict[str, str]
    flatten_cnames: bool
    log_queries: bool
    upstream_cache_ttl: int
    workers: int = 0  # 0 = auto (cpu_count), 1 = single-process
    blocked_response_subnets: list[str] = Field(default_factory=list)
    # TTL in seconds for answers to registered names. Unset keeps the
    # defaults: 60s for A records, and for flattened CNAMEs the TTL of the
    # target's upstream A record.
    record_ttl: int | None = Field(default=None, gt=0)

    @field_validator("blocked_response_subnets")
    @classmethod
    def _validate_blocked_response_subnets(cls, v: list[str]) -> list[str]:
        for subnet in v:
            ipaddress.ip_network(subnet)
        return v


class ZoneFilePluginConfig(BaseModel):
    target_file: str
    allow_duplicates: bool


class PrintLabelsPluginConfig(BaseModel):
    target_file: str
    run_once: bool


class PluginsConfig(BaseModel):
    dnsserver: DnsServerPluginConfig | None = None
    dns_zone_file: ZoneFilePluginConfig | None = None
    print_all_labels: PrintLabelsPluginConfig | None = None

    @model_validator(mode="after")
    def _require_at_least_one_plugin(self) -> "PluginsConfig":
        if self.dnsserver is None and self.dns_zone_file is None and self.print_all_labels is None:
            raise ValueError("At least one plugin must be configured")
        return self


class TailingConfig(BaseModel):
    url: str
    api_key: str | None = None
    interval: int
    host_id: str


class ServerConfig(BaseModel):
    mode: str
    log_level: str
    listen: ListenConfig
    auth: AuthConfig
    staleness: StalenessConfig
    plugins: PluginsConfig
    tailing: TailingConfig | None = None


# ── Sidecar config ─────────────────────────────────────────────────


class DockerConfig(BaseModel):
    socket: str
    label_prefix: str


class ServerTarget(BaseModel):
    url: str
    api_key: str


class StaticRecord(BaseModel):
    domain: str
    record_type: str
    target: str | None = None
    description: str


class SidecarConfig(BaseModel):
    mode: str
    log_level: str
    host_id: str
    docker: DockerConfig
    servers: list[ServerTarget]
    heartbeat_interval: int
    # Seconds without any server acknowledging a report before the sidecar
    # exits with a failure, so its supervisor restarts it with fresh
    # networking. Keep it below the servers' remove_after.
    report_ack_timeout: int = 120
    static_records: list[StaticRecord] | None = None
    static_records_dir: str | None = None

    @field_validator("servers")
    @classmethod
    def _require_servers(cls, v: list[ServerTarget]) -> list[ServerTarget]:
        if not v:
            raise ValueError("At least one server must be configured")
        return v

    @field_validator("report_ack_timeout")
    @classmethod
    def _positive_ack_timeout(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("report_ack_timeout must be positive")
        return v


# ── Loader ─────────────────────────────────────────────────────────


def load_config(path: str | Path | None = None) -> ServerConfig | SidecarConfig:
    """Load and validate config from YAML file.

    Resolution order:
    1. Explicit path argument
    2. CHASQUI_CONFIG env var
    3. ./config.yml (no default fallback — must exist)
    """
    if path is None:
        path = os.environ.get("CHASQUI_CONFIG", "config.yml")

    config_path = Path(path)
    if not config_path.exists():
        print(f"FATAL: Config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    with open(config_path) as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}

    mode = raw.get("mode") or os.environ.get("CHASQUI_MODE", "")
    if not mode:
        print("FATAL: 'mode' must be set in config or CHASQUI_MODE env var", file=sys.stderr)
        sys.exit(1)

    raw["mode"] = mode

    try:
        if mode == "server":
            return ServerConfig(**raw)
        elif mode == "sidecar":
            return SidecarConfig(**raw)
        else:
            print(f"FATAL: Unknown mode '{mode}'. Must be 'server' or 'sidecar'.", file=sys.stderr)
            sys.exit(1)
    except Exception as e:
        print(f"FATAL: Config validation failed: {e}", file=sys.stderr)
        sys.exit(1)
