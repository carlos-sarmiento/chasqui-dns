"""Data models for ChasquiDNS."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field


class RecordType(str, Enum):
    A = "A"
    CNAME = "CNAME"


class RecordSource(str, Enum):
    DOCKER = "docker"
    CONFIG = "config"


class DnsRecord(BaseModel):
    """A single DNS record."""

    domain: str
    record_type: RecordType
    target: str
    source: RecordSource = RecordSource.DOCKER
    container_name: str = ""
    service_name: str = ""
    description: str = ""
    labels: dict[str, str] = Field(default_factory=dict)


class HostReport(BaseModel):
    """Payload sent by a sidecar to the server."""

    host_id: str
    host_ip: str = ""
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    records: list[DnsRecord] = Field(default_factory=list)


class HostStatus(BaseModel):
    """Status of a registered sidecar host."""

    host_id: str
    host_ip: str = ""
    last_seen: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    record_count: int = 0
    status: str = "healthy"  # healthy | stale | removed
