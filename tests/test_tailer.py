"""Tests for tailing another chasqui-dns server."""

from __future__ import annotations

import socket

import httpx
import pytest
import respx

from chasquidns.config import TailingConfig
from chasquidns.server.record_store import RecordStore
from chasquidns.server.tailer import Tailer

RECORDS = [{"domain": "app.example.com", "record_type": "A", "target": "10.0.0.1"}]


def _store() -> RecordStore:
    return RecordStore(stale_after=90, remove_after=300)


def _config(url: str, **kwargs) -> TailingConfig:
    return TailingConfig(url=url, api_key="tail-key", interval=5, host_id="tailed", **kwargs)


def test_tls_is_verified() -> None:
    tailer = Tailer(_config("https://10.0.0.7/chasqui"), _store())
    pool = tailer._client._transport._pool  # type: ignore[attr-defined]
    assert pool._ssl_context.verify_mode.name == "CERT_REQUIRED"
    assert pool._ssl_context.check_hostname is True


def test_does_not_patch_the_process_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    original = socket.getaddrinfo
    monkeypatch.setattr(socket, "gethostbyname", lambda host: "10.0.0.7")
    Tailer(_config("https://chasqui.example.com/chasqui"), _store())
    assert socket.getaddrinfo is original


@respx.mock
async def test_pinned_ip_keeps_host_and_tls_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "gethostbyname", lambda host: "10.0.0.7")
    route = respx.get("https://10.0.0.7:8443/chasqui/api/v1/records").mock(
        return_value=httpx.Response(200, json=RECORDS)
    )
    store = _store()
    tailer = Tailer(_config("https://chasqui.example.com:8443/chasqui"), store)

    await tailer._poll()

    request = route.calls.last.request
    assert request.headers["host"] == "chasqui.example.com:8443"
    assert request.headers["authorization"] == "Bearer tail-key"
    assert request.extensions["sni_hostname"] == "chasqui.example.com"
    assert [r.domain for r in await store.get_all_records()] == ["app.example.com"]


@respx.mock
async def test_ip_url_is_used_as_is() -> None:
    route = respx.get("http://10.0.0.7:8080/api/v1/records").mock(return_value=httpx.Response(200, json=RECORDS))
    tailer = Tailer(_config("http://10.0.0.7:8080"), _store())
    await tailer._poll()
    assert route.called
    assert "sni_hostname" not in route.calls.last.request.extensions
