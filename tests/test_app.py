"""Tests for the ChasquiDNS HTTP API."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from chasquidns.models import DnsRecord, HostReport, RecordType
from chasquidns.server.app import create_app


async def test_records_include_expiration_timestamp(server_config) -> None:
    app = create_app(server_config)
    transport = httpx.ASGITransport(app=app)
    report = HostReport(
        host_id="host1",
        records=[DnsRecord(domain="app.example.com", record_type=RecordType.A, target="10.0.0.1")],
    )

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/api/v1/report",
            headers={"Authorization": "Bearer test-key-123"},
            json=report.model_dump(mode="json"),
        )
        assert response.status_code == 200

        response = await client.get("/api/v1/records")

    assert response.status_code == 200
    records = response.json()
    assert len(records) == 1
    expires_at = datetime.fromisoformat(records[0]["expires_at"])
    remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
    assert 295 <= remaining <= 300
