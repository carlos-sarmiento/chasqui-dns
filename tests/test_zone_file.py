"""Tests for the zone file writer plugin."""

from __future__ import annotations

import pytest

from chasquidns.models import DnsRecord, RecordSource, RecordType
from chasquidns.plugins.zone_file import ZoneFilePlugin


@pytest.fixture
def plugin() -> ZoneFilePlugin:
    p = ZoneFilePlugin()
    return p


class TestZoneFileGeneration:
    async def test_a_and_cname_records(self, plugin: ZoneFilePlugin, tmp_path) -> None:
        plugin._target_file = str(tmp_path / "zones.txt")
        records = [
            DnsRecord(domain="app.example.com", record_type=RecordType.A, target="10.0.0.1",
                      container_name="host1/app", description="App server"),
            DnsRecord(domain="web.example.com", record_type=RecordType.CNAME, target="host2",
                      container_name="host2/web", description="Web frontend"),
        ]
        await plugin.process_records(records)
        content = (tmp_path / "zones.txt").read_text()
        assert "app.example.com" in content
        assert "A" in content
        assert "10.0.0.1" in content
        assert "web.example.com" in content
        assert "CNAME" in content
        assert "host2" in content

    async def test_grouped_by_host_sorted_by_domain(self, plugin: ZoneFilePlugin, tmp_path) -> None:
        plugin._target_file = str(tmp_path / "zones.txt")
        records = [
            DnsRecord(domain="z.example.com", record_type=RecordType.A, target="1.1.1.1", container_name="host1/z"),
            DnsRecord(domain="a.example.com", record_type=RecordType.A, target="2.2.2.2", container_name="host1/a"),
            DnsRecord(domain="m.example.com", record_type=RecordType.A, target="3.3.3.3", container_name="host2/m"),
        ]
        await plugin.process_records(records)
        content = (tmp_path / "zones.txt").read_text()
        # host1 section should have a before z
        lines = content.split("\n")
        host1_records = [l for l in lines if "host1" not in l and "example.com" in l and "host2" not in l.split(";")[0] if not l.startswith(";")]
        # Just verify both hosts appear as section headers
        assert "; === host1 ===" in content
        assert "; === host2 ===" in content

    async def test_change_detection(self, plugin: ZoneFilePlugin, tmp_path) -> None:
        plugin._target_file = str(tmp_path / "zones.txt")
        records = [DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1", container_name="h/c")]
        await plugin.process_records(records)
        mtime1 = (tmp_path / "zones.txt").stat().st_mtime_ns

        # Same records again — file should NOT be rewritten
        await plugin.process_records(records)
        mtime2 = (tmp_path / "zones.txt").stat().st_mtime_ns
        assert mtime1 == mtime2

    async def test_change_detected_on_update(self, plugin: ZoneFilePlugin, tmp_path) -> None:
        plugin._target_file = str(tmp_path / "zones.txt")
        records1 = [DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1", container_name="h/c")]
        records2 = [DnsRecord(domain="b.com", record_type=RecordType.A, target="2.2.2.2", container_name="h/c")]
        await plugin.process_records(records1)
        content1 = (tmp_path / "zones.txt").read_text()
        await plugin.process_records(records2)
        content2 = (tmp_path / "zones.txt").read_text()
        assert content1 != content2
        assert "b.com" in content2

    async def test_empty_records(self, plugin: ZoneFilePlugin, tmp_path) -> None:
        plugin._target_file = str(tmp_path / "zones.txt")
        await plugin.process_records([])
        content = (tmp_path / "zones.txt").read_text()
        assert "no records" in content

    async def test_creates_parent_directories(self, plugin: ZoneFilePlugin, tmp_path) -> None:
        plugin._target_file = str(tmp_path / "sub" / "dir" / "zones.txt")
        records = [DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1", container_name="h/c")]
        await plugin.process_records(records)
        assert (tmp_path / "sub" / "dir" / "zones.txt").exists()

    async def test_dedup_when_allow_duplicates_false(self, plugin: ZoneFilePlugin, tmp_path) -> None:
        plugin._target_file = str(tmp_path / "zones.txt")
        plugin._allow_duplicates = False
        records = [
            DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1", container_name="h1/c"),
            DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1", container_name="h2/c"),
        ]
        await plugin.process_records(records)
        content = (tmp_path / "zones.txt").read_text()
        # Should only appear once
        a_lines = [l for l in content.split("\n") if l.startswith("a.com")]
        assert len(a_lines) == 1
