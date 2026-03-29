"""FastAPI application for the ChasquiDNS server."""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import logging

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..config import ServerConfig
from ..log import get_logger
from ..models import DnsRecord, HostReport, HostStatus
from ..plugins.registry import PluginRegistry
from .record_store import RecordStore
from .tailer import Tailer

_store: RecordStore | None = None
_config: ServerConfig | None = None
_registry: PluginRegistry | None = None
log = get_logger("server.app")

UI_DIR = Path(__file__).parent / "ui"


def _get_store() -> RecordStore:
    assert _store is not None
    return _store


def _check_auth(request: Request) -> None:
    assert _config is not None
    auth = request.headers.get("Authorization", "")
    if auth != f"Bearer {_config.auth.api_key}":
        raise HTTPException(status_code=401, detail="Unauthorized")


async def _on_records_changed() -> None:
    """Called when the record store changes — push to plugins."""
    if _store is None or _registry is None:
        return
    records = await _store.get_all_records()
    await _registry.process_records(records)


def create_app(config: ServerConfig) -> FastAPI:
    global _store, _config, _registry

    _config = config
    _store = RecordStore(
        stale_after=config.staleness.stale_after,
        remove_after=config.staleness.remove_after,
        on_change=_on_records_changed,
    )
    _registry = PluginRegistry()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Configure and start plugins
        assert _registry is not None and _config is not None and _store is not None
        await _registry.configure_from_config(_config.plugins)
        asyncio.create_task(_store.start_staleness_checker())
        if _config.tailing:
            tailer = Tailer(_config.tailing, _store)
            asyncio.create_task(tailer.start())
        log.info("server started")
        try:
            yield
        except asyncio.CancelledError:
            pass
        finally:
            await _registry.shutdown()
            log.info("server stopped")

    app = FastAPI(title="ChasquiDNS", lifespan=lifespan)

    @app.post("/api/v1/report")
    async def report(body: HostReport, _: None = Depends(_check_auth)) -> dict[str, str]:
        bad = [r for r in body.records if r.has_bare_hostname_target()]
        if bad:
            domains = ", ".join(f"{r.domain} -> {r.target}" for r in bad)
            raise HTTPException(
                status_code=422,
                detail=f"CNAME target must be a fully qualified domain name: {domains}",
            )
        store = _get_store()
        await store.update(body)
        log.info("report received", host_id=body.host_id, records=len(body.records))
        return {"status": "ok"}

    @app.get("/api/v1/records")
    async def get_records() -> list[dict[str, Any]]:
        store = _get_store()
        records = await store.get_all_records()
        return [r.model_dump() for r in records]

    @app.get("/api/v1/hosts")
    async def get_hosts() -> list[dict[str, Any]]:
        store = _get_store()
        hosts = await store.get_hosts()
        return [h.model_dump() for h in hosts]

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "hostname": socket.gethostname()}

    # Serve Web UI
    @app.get("/")
    async def index():
        return FileResponse(UI_DIR / "index.html")

    if UI_DIR.exists():
        app.mount("/ui", StaticFiles(directory=str(UI_DIR)), name="ui")

    return app


async def start_server(app: FastAPI, config: ServerConfig) -> None:
    # Suppress uvicorn's own logging — we use structlog
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.CRITICAL)

    uvi_config = uvicorn.Config(
        app,
        host=config.listen.api_bind,
        port=config.listen.api_port,
        log_level="critical",
        access_log=False,
    )
    server = uvicorn.Server(uvi_config)
    await server.serve()
