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
    host_id: str = ""
    container_name: str = ""
    service_name: str = ""
    description: str = ""
    labels: dict[str, str] = Field(default_factory=dict)

    def has_bare_hostname_target(self) -> bool:
        """Return True if this is a CNAME with a single-label target (e.g. 'core.' or 'home')."""
        if self.record_type != RecordType.CNAME:
            return False
        target = self.target.rstrip(".")
        return "." not in target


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
