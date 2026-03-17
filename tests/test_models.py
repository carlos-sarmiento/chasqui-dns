"""Tests for data models."""

from __future__ import annotations

from datetime import datetime, timezone

from chasquidns.models import DnsRecord, HostReport, RecordSource, RecordType


class TestRecordType:
    def test_values(self) -> None:
        assert RecordType.A == "A"
        assert RecordType.CNAME == "CNAME"

    def test_from_string(self) -> None:
        assert RecordType("A") is RecordType.A
        assert RecordType("CNAME") is RecordType.CNAME


class TestDnsRecord:
    def test_serialization(self) -> None:
        record = DnsRecord(
            domain="app.example.com",
            record_type=RecordType.A,
            target="10.0.0.1",
            source=RecordSource.DOCKER,
            container_name="host1/app",
            service_name="app",
            description="Test app",
            labels={"env": "prod"},
        )
        data = record.model_dump()
        assert data["domain"] == "app.example.com"
        assert data["record_type"] == "A"
        assert data["source"] == "docker"
        assert data["labels"] == {"env": "prod"}

    def test_deserialization(self) -> None:
        data = {
            "domain": "web.example.com",
            "record_type": "CNAME",
            "target": "host2",
            "source": "config",
            "container_name": "",
            "service_name": "",
            "description": "Static record",
            "labels": {},
        }
        record = DnsRecord(**data)
        assert record.record_type == RecordType.CNAME
        assert record.source == RecordSource.CONFIG

    def test_defaults(self) -> None:
        record = DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1")
        assert record.source == RecordSource.DOCKER
        assert record.container_name == ""
        assert record.labels == {}


class TestHostReport:
    def test_serialization_roundtrip(self) -> None:
        report = HostReport(
            host_id="host1",
            host_ip="10.0.0.1",
            records=[
                DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1"),
                DnsRecord(domain="b.com", record_type=RecordType.CNAME, target="host1"),
            ],
        )
        data = report.model_dump(mode="json")
        restored = HostReport(**data)
        assert restored.host_id == "host1"
        assert len(restored.records) == 2
        assert restored.records[0].domain == "a.com"

    def test_timestamp_auto_set(self) -> None:
        report = HostReport(host_id="h1")
        assert report.timestamp is not None
        assert report.timestamp.tzinfo == timezone.utc

    def test_empty_records_default(self) -> None:
        report = HostReport(host_id="h1")
        assert report.records == []
