"""In-memory DNS record store with per-host tracking and staleness detection."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import DnsRecord, HostReport, HostStatus, RecordType
from .cname_validator import validate_records


class RecordStore:
    """Thread-safe in-memory record aggregation with staleness tracking."""

    def __init__(
        self,
        stale_after: int,
        remove_after: int,
        on_change: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        self._stale_after = stale_after
        self._remove_after = remove_after
        self._on_change = on_change
        self._lock = asyncio.Lock()
        # host_id → (last_seen_monotonic, last_seen_wall, host_ip, records)
        self._hosts: dict[str, tuple[float, datetime, str, list[DnsRecord]]] = {}

    async def update(self, report: HostReport) -> None:
        """Process a sidecar report — replace that host's record set.

        CNAME records are validated: their target must resolve to A/AAAA.
        If a CNAME target is unresolvable:
        - Existing domain → refreshed with old record (keeps serving)
        - New domain → dropped (not registered)
        """
        # Build a map of existing records by domain for this host
        existing: dict[str, DnsRecord] = {}
        async with self._lock:
            if report.host_id in self._hosts:
                for r in self._hosts[report.host_id][3]:
                    existing[r.domain] = r

        # Validate CNAME targets — validator handles preservation
        validated = await validate_records(list(report.records), existing)

        async with self._lock:
            self._hosts[report.host_id] = (
                time.monotonic(),
                datetime.now(timezone.utc),
                report.host_ip,
                validated,
            )
        if self._on_change:
            await self._on_change()

    async def get_all_records(self) -> list[DnsRecord]:
        """Return all records from non-removed hosts, tagged with host_id."""
        records_with_expiry = await self.get_records_with_expiry()
        return [record for record, _ in records_with_expiry]

    async def get_records_with_expiry(self) -> list[tuple[DnsRecord, datetime]]:
        """Return records paired with the time their source host expires."""
        await self._prune()
        async with self._lock:
            records: list[tuple[DnsRecord, datetime]] = []
            for host_id, (_, last_seen_wall, _, host_records) in self._hosts.items():
                expires_at = last_seen_wall + timedelta(seconds=self._remove_after)
                for r in host_records:
                    # Tag record with host_id so plugins can group by host
                    if not r.host_id:
                        r = r.model_copy(update={"host_id": host_id})
                    records.append((r, expires_at))
            return records

    async def get_hosts(self) -> list[HostStatus]:
        """Return status for all known hosts."""
        await self._prune()
        now = time.monotonic()
        async with self._lock:
            result: list[HostStatus] = []
            for host_id, (last_seen_mono, last_seen_wall, host_ip, records) in self._hosts.items():
                age = now - last_seen_mono
                if age > self._stale_after:
                    status = "stale"
                else:
                    status = "healthy"
                result.append(
                    HostStatus(
                        host_id=host_id,
                        host_ip=host_ip,
                        last_seen=last_seen_wall,
                        record_count=len(records),
                        status=status,
                    )
                )
            return result

    async def _prune(self) -> None:
        """Remove hosts that haven't reported within remove_after."""
        now = time.monotonic()
        changed = False
        async with self._lock:
            to_remove = [
                hid
                for hid, (last_seen, _, _, _) in self._hosts.items()
                if now - last_seen > self._remove_after
            ]
            for hid in to_remove:
                del self._hosts[hid]
                changed = True
        if changed and self._on_change:
            await self._on_change()

    async def start_staleness_checker(self) -> None:
        """Periodically check and prune stale hosts."""
        while True:
            await asyncio.sleep(30)
            await self._prune()
