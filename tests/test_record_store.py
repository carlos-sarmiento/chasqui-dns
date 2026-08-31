"""Tests for the in-memory record store."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from chasquidns.models import DnsRecord, HostReport, RecordType
from chasquidns.server.record_store import RecordStore


@pytest.fixture
def on_change() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def store(on_change: AsyncMock) -> RecordStore:
    return RecordStore(stale_after=5, remove_after=10, on_change=on_change)


class TestRecordStore:
    async def test_update_stores_records(self, store: RecordStore, sample_host_report: HostReport) -> None:
        await store.update(sample_host_report)
        records = await store.get_all_records()
        assert len(records) == 1
        assert records[0].domain == "app.example.com"

    async def test_update_replaces_records(self, store: RecordStore) -> None:
        report1 = HostReport(
            host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")]
        )
        report2 = HostReport(
            host_id="h1", records=[DnsRecord(domain="b.com", record_type=RecordType.A, target="2.2.2.2")]
        )
        await store.update(report1)
        await store.update(report2)
        records = await store.get_all_records()
        assert len(records) == 1
        assert records[0].domain == "b.com"

    async def test_multiple_hosts(self, store: RecordStore) -> None:
        r1 = HostReport(
            host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")]
        )
        r2 = HostReport(
            host_id="h2", records=[DnsRecord(domain="b.com", record_type=RecordType.A, target="2.2.2.2")]
        )
        await store.update(r1)
        await store.update(r2)
        records = await store.get_all_records()
        assert len(records) == 2
        domains = {r.domain for r in records}
        assert domains == {"a.com", "b.com"}

    async def test_on_change_fires_on_update(self, store: RecordStore, on_change: AsyncMock) -> None:
        report = HostReport(
            host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")]
        )
        await store.update(report)
        on_change.assert_awaited_once()

    async def test_stale_host_detected(self, store: RecordStore) -> None:
        report = HostReport(host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")])
        await store.update(report)

        # Artificially age the entry past stale_after (5s)
        # Tuple: (monotonic, wall_time, ip, records)
        _, wall, ip, recs = store._hosts["h1"]
        store._hosts["h1"] = (time.monotonic() - 7, wall, ip, recs)
        hosts = await store.get_hosts()
        assert len(hosts) == 1
        assert hosts[0].status == "stale"

    async def test_prune_removes_old_hosts(self, store: RecordStore, on_change: AsyncMock) -> None:
        report = HostReport(host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")])
        await store.update(report)
        on_change.reset_mock()

        # Age past remove_after (10s)
        _, wall, ip, recs = store._hosts["h1"]
        store._hosts["h1"] = (time.monotonic() - 15, wall, ip, recs)
        records = await store.get_all_records()
        assert len(records) == 0
        on_change.assert_awaited_once()  # on_change fires for prune

    async def test_prune_only_removes_expired(self, store: RecordStore) -> None:
        r1 = HostReport(host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")])
        r2 = HostReport(host_id="h2", records=[DnsRecord(domain="b.com", record_type=RecordType.A, target="2.2.2.2")])
        await store.update(r1)
        await store.update(r2)

        # Only age h1 past remove_after
        _, wall, ip, recs = store._hosts["h1"]
        store._hosts["h1"] = (time.monotonic() - 15, wall, ip, recs)
        records = await store.get_all_records()
        assert len(records) == 1
        assert records[0].domain == "b.com"

    async def test_get_hosts_returns_real_timestamps(self, store: RecordStore) -> None:
        report = HostReport(host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")])
        before = datetime.now(timezone.utc)
        await store.update(report)
        after = datetime.now(timezone.utc)
        hosts = await store.get_hosts()
        assert len(hosts) == 1
        assert before <= hosts[0].last_seen <= after

    async def test_get_records_with_expiry_uses_host_removal_deadline(self, store: RecordStore) -> None:
        report = HostReport(host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")])
        before = datetime.now(timezone.utc)
        await store.update(report)
        records = await store.get_records_with_expiry()

        assert len(records) == 1
        record, expires_at = records[0]
        assert record.domain == "a.com"
        assert before.timestamp() + 10 <= expires_at.timestamp() <= datetime.now(timezone.utc).timestamp() + 10

    async def test_no_on_change_when_none(self) -> None:
        store = RecordStore(stale_after=5, remove_after=10, on_change=None)
        report = HostReport(host_id="h1", records=[DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")])
        await store.update(report)  # should not raise
        records = await store.get_all_records()
        assert len(records) == 1
