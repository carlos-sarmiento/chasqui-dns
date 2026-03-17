"""Base class for ChasquiDNS plugins."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import DnsRecord


class ChasquiPlugin(ABC):
    """Base class for all ChasquiDNS plugins."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Plugin name used in config."""
        ...

    @abstractmethod
    async def configure(self, config: dict) -> None:
        """Called once with plugin-specific config."""
        ...

    @abstractmethod
    async def process_records(self, records: list[DnsRecord]) -> None:
        """Called whenever the record set changes."""
        ...

    async def shutdown(self) -> None:
        """Called on graceful shutdown."""
        pass
