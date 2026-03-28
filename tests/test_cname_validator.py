"""Tests for CNAME target validation."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from chasquidns.models import DnsRecord, HostReport, RecordType, RecordSource
from chasquidns.server.cname_validator import validate_records, resolve_target, _cache
from chasquidns.server.record_store import RecordStore


@pytest.fixture(autouse=True)
def clear_cache():
    """Clear the resolution cache between tests."""
    _cache.clear()
    yield
    _cache.clear()


def _a_record(domain: str, target: str = "10.0.0.1") -> DnsRecord:
    return DnsRecord(domain=domain, record_type=RecordType.A, target=target)


def _cname_record(domain: str, target: str) -> DnsRecord:
    return DnsRecord(domain=domain, record_type=RecordType.CNAME, target=target)


class TestResolveTarget:
    async def test_resolvable_target(self) -> None:
        with patch("chasquidns.server.cname_validator.asyncio") as mock_asyncio:
            mock_loop = AsyncMock()
            mock_loop.getaddrinfo = AsyncMock(return_value=[("AF_INET", None, None, None, ("1.2.3.4", 0))])
            mock_asyncio.get_running_loop.return_value = mock_loop
            assert await resolve_target("example.com") is True
            # Should be cached
            assert "example.com" in _cache

    async def test_unresolvable_target(self) -> None:
        with patch("chasquidns.server.cname_validator.asyncio") as mock_asyncio:
            mock_loop = AsyncMock()
            mock_loop.getaddrinfo = AsyncMock(side_effect=OSError("DNS failed"))
            mock_asyncio.get_running_loop.return_value = mock_loop
            assert await resolve_target("nonexistent.invalid") is False
            # Should NOT be cached (no negative caching)
            assert "nonexistent.invalid" not in _cache

    async def test_positive_cache_hit(self) -> None:
        _cache["cached.com"] = time.monotonic()
        assert await resolve_target("cached.com") is True

    async def test_positive_cache_expired(self) -> None:
        _cache["expired.com"] = time.monotonic() - 400  # expired
        with patch("chasquidns.server.cname_validator.asyncio") as mock_asyncio:
            mock_loop = AsyncMock()
            mock_loop.getaddrinfo = AsyncMock(side_effect=OSError("DNS failed"))
            mock_asyncio.get_running_loop.return_value = mock_loop
            # Cache expired, re-resolves and fails
            assert await resolve_target("expired.com") is False
            # Expired entry cleaned up, no negative cache
            assert "expired.com" not in _cache

    async def test_strips_trailing_dot(self) -> None:
        _cache["example.com"] = time.monotonic()
        assert await resolve_target("example.com.") is True

    async def test_no_negative_caching_allows_retry(self) -> None:
        """After a failure, the next call re-resolves (no negative cache)."""
        with patch("chasquidns.server.cname_validator.asyncio") as mock_asyncio:
            mock_loop = AsyncMock()
            mock_loop.getaddrinfo = AsyncMock(side_effect=OSError("DNS failed"))
            mock_asyncio.get_running_loop.return_value = mock_loop
            assert await resolve_target("flaky.com") is False

        # Now it resolves
        with patch("chasquidns.server.cname_validator.asyncio") as mock_asyncio:
            mock_loop = AsyncMock()
            mock_loop.getaddrinfo = AsyncMock(return_value=[("AF_INET", None, None, None, ("1.2.3.4", 0))])
            mock_asyncio.get_running_loop.return_value = mock_loop
            assert await resolve_target("flaky.com") is True


class TestValidateRecords:
    async def test_a_records_pass_through(self) -> None:
        records = [_a_record("web.example.com"), _a_record("api.example.com")]
        result = await validate_records(records, {})
        assert len(result) == 2

    async def test_resolvable_cname_accepted(self) -> None:
        with patch("chasquidns.server.cname_validator.resolve_target", return_value=True):
            records = [_cname_record("app.example.com", "real.host.com")]
            result = await validate_records(records, {})
            assert len(result) == 1

    async def test_unresolvable_cname_rejected_when_new(self) -> None:
        """New CNAME with unresolvable target → dropped."""
        with patch("chasquidns.server.cname_validator.resolve_target", return_value=False):
            records = [_cname_record("app.example.com", "dead.host.com")]
            result = await validate_records(records, {})
            assert len(result) == 0

    async def test_unresolvable_cname_refreshed_when_existing(self) -> None:
        """Existing CNAME with unresolvable target → refresh with old record."""
        old = _cname_record("app.example.com", "old.host.com")
        existing = {"app.example.com": old}
        with patch("chasquidns.server.cname_validator.resolve_target", return_value=False):
            records = [_cname_record("app.example.com", "dead.host.com")]
            result = await validate_records(records, existing)
            assert len(result) == 1
            assert result[0].target == "old.host.com"  # preserved the old record

    async def test_mixed_records(self) -> None:
        with patch("chasquidns.server.cname_validator.resolve_target", return_value=True):
            records = [
                _a_record("web.example.com"),
                _cname_record("app.example.com", "real.host.com"),
                _a_record("api.example.com"),
            ]
            result = await validate_records(records, {})
            assert len(result) == 3


class TestRecordStoreWithValidation:
    async def test_valid_cname_stored(self) -> None:
        store = RecordStore(stale_after=90, remove_after=300)
        with patch("chasquidns.server.record_store.validate_records", new_callable=AsyncMock) as mock_validate:
            records = [_a_record("web.example.com"), _cname_record("app.example.com", "host.com")]
            mock_validate.return_value = records
            report = HostReport(host_id="h1", records=records)
            await store.update(report)
            all_records = await store.get_all_records()
            assert len(all_records) == 2

    async def test_existing_cname_refreshed_on_failure(self) -> None:
        """Existing CNAME that fails resolution is refreshed via validator."""
        store = RecordStore(stale_after=90, remove_after=300)
        old_cname = _cname_record("app.example.com", "old.host.com")

        # First update: store with a valid CNAME
        with patch("chasquidns.server.record_store.validate_records", new_callable=AsyncMock) as mock_validate:
            mock_validate.return_value = [old_cname]
            await store.update(HostReport(host_id="h1", records=[old_cname]))

        # Second update: validator refreshes with old record
        with patch("chasquidns.server.record_store.validate_records", new_callable=AsyncMock) as mock_validate:
            mock_validate.return_value = [old_cname]  # validator returns old record
            await store.update(HostReport(host_id="h1", records=[_cname_record("app.example.com", "dead.host.com")]))

            all_records = await store.get_all_records()
            cname_records = [r for r in all_records if r.record_type == RecordType.CNAME]
            assert len(cname_records) == 1
            assert cname_records[0].target == "old.host.com"

    async def test_new_invalid_cname_not_stored(self) -> None:
        store = RecordStore(stale_after=90, remove_after=300)
        with patch("chasquidns.server.record_store.validate_records", new_callable=AsyncMock) as mock_validate:
            mock_validate.return_value = []  # validator rejects
            await store.update(HostReport(host_id="h1", records=[_cname_record("app.example.com", "dead.host.com")]))
            all_records = await store.get_all_records()
            assert len(all_records) == 0
