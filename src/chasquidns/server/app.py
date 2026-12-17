"""FastAPI application for the ChasquiDNS server."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import re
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
from ..models import DnsRecord, HostReport, HostStatus, RecordSource, RecordType
from ..plugins.registry import PluginRegistry
from .host_lookup import client_ip, lookup_host_names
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


_GROUP_NAME = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def _bearer_valid(auth: str) -> bool:
    """Whether auth is "Bearer <key>" for a configured key, in constant time."""
    assert _config is not None
    scheme, _, token = auth.partition(" ")
    if scheme != "Bearer" or not token:
        return False
    supplied = token.encode()
    valid = False
    # Compare against every key so timing does not reveal which one matched.
    for key in [_config.auth.api_key, *_config.auth.previous_api_keys]:
        valid |= hmac.compare_digest(supplied, key.encode())
    return valid


def _check_auth(request: Request) -> None:
    """Require a sidecar/tailer bearer key."""
    if not _bearer_valid(request.headers.get("Authorization", "")):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _single_header(request: Request, name: str) -> str | None:
    values = request.headers.getlist(name)
    return values[0] if len(values) == 1 else None


def _human_refusal(request: Request) -> str | None:
    """Why a trusted proxy does not vouch for an allowed human, or None if it does."""
    assert _config is not None
    browser = _config.auth.browser
    if browser is None:
        return "browser access not configured"
    # Identity headers count only from a configured proxy, judged by the
    # socket peer, never by a forwarded address.
    peer = request.client.host if request.client else None
    try:
        peer_ip = ipaddress.ip_address(peer or "")
    except ValueError:
        return "peer is not a trusted proxy"
    if isinstance(peer_ip, ipaddress.IPv6Address) and peer_ip.ipv4_mapped:
        peer_ip = peer_ip.ipv4_mapped
    proxies = [ipaddress.ip_network(n) for n in _config.listen.trusted_proxies]
    if not any(peer_ip in network for network in proxies):
        return "peer is not a trusted proxy"
    if _single_header(request, "X-Auth-Kind") != "human":
        return "no human identity"
    if _single_header(request, "X-Auth-Issuer") != browser.issuer:
        return "unexpected issuer"
    if not _single_header(request, "X-Auth-Subject") or not _single_header(request, "X-Auth-Session"):
        return "incomplete identity"
    groups_header = _single_header(request, "X-Auth-Groups")
    if groups_header is None:
        return "missing groups"
    groups = [g for g in groups_header.split(",") if g]
    if any(not _GROUP_NAME.match(g) for g in groups):
        return "malformed groups"
    # The dashboard only reads; still refuse requests a browser marks as
    # coming from another site.
    if _single_header(request, "Sec-Fetch-Site") != "same-origin":
        return "not a same-origin request"
    if not set(groups) & set(browser.allowed_groups):
        return "group not allowed"
    return None


def _check_read_auth(request: Request) -> None:
    """Require a bearer key, or a trusted human for the dashboard.

    A request that carries Authorization is judged on it alone; a bad key
    never falls back to the browser identity.
    """
    auth = request.headers.get("Authorization")
    if auth is not None:
        if not _bearer_valid(auth):
            raise HTTPException(status_code=401, detail="Unauthorized")
        return
    refusal = _human_refusal(request)
    if refusal is not None:
        log.info("read refused", path=request.url.path, reason=refusal)
        raise HTTPException(status_code=401, detail="Unauthorized")


async def _on_records_changed() -> None:
    """Called when the record store changes — push to plugins."""
    if _store is None or _registry is None:
        return
    records = await _store.get_all_records()
    await _registry.process_records(records)


async def _seed_from_zone_file(zone_path: str, store: RecordStore) -> None:
    """Import records from a zone file to seed the store on startup."""
    path = Path(zone_path)
    if not path.exists():
        log.debug("zone file not found, skipping seed", path=zone_path)
        return

    records_by_host: dict[str, list[DnsRecord]] = {}
    current_host = "zone-import"

    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        # Track host group headers: "; === host.name ==="
        if line.startswith("; ===") and line.endswith("==="):
            current_host = line.strip("; =").strip()
            continue
        if line.startswith(";"):
            continue

        # Parse: domain  TYPE  target  ; source | description
        comment = ""
        if ";" in line:
            line, comment = line.split(";", 1)
            comment = comment.strip()

        parts = line.split()
        if len(parts) < 3:
            continue

        domain, rtype, target = parts[0], parts[1], parts[2]
        try:
            record_type = RecordType(rtype)
        except ValueError:
            continue

        # Parse comment for source and description
        source = RecordSource.DOCKER
        description = ""
        if comment:
            comment_parts = [p.strip() for p in comment.split("|")]
            if comment_parts:
                try:
                    source = RecordSource(comment_parts[0])
                except ValueError:
                    pass
                if len(comment_parts) > 1:
                    description = comment_parts[1]

        record = DnsRecord(
            domain=domain,
            record_type=record_type,
            target=target,
            source=source,
            host_id=current_host,
            description=description,
        )
        records_by_host.setdefault(current_host, []).append(record)

    total = sum(len(recs) for recs in records_by_host.values())
    if not total:
        return

    for host_id, records in records_by_host.items():
        report = HostReport(host_id=host_id, records=records)
        await store.update(report)

    log.info("zone file imported", path=zone_path, records=total, hosts=len(records_by_host))


def create_app(config: ServerConfig) -> FastAPI:
    global _store, _config, _registry

    _config = config
    _store = RecordStore(
        stale_after=config.staleness.stale_after,
        remove_after=config.staleness.remove_after,
        on_change=_on_records_changed,
    )
    _registry = PluginRegistry()
    trusted_proxies = [ipaddress.ip_network(n) for n in config.listen.trusted_proxies]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Configure and start plugins
        assert _registry is not None and _config is not None and _store is not None
        await _registry.configure_from_config(_config.plugins)
        # Seed records from zone file if available
        if _config.plugins.dns_zone_file:
            await _seed_from_zone_file(_config.plugins.dns_zone_file.target_file, _store)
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

    @app.get("/api/v1/whoami")
    async def whoami(request: Request, _: None = Depends(_check_auth)) -> dict[str, Any]:
        """Report the caller's IP and the host names that resolve to it."""
        ip = client_ip(
            request.client.host if request.client else None,
            request.headers.get("X-Forwarded-For"),
            trusted_proxies,
        )
        if ip is None:
            raise HTTPException(status_code=400, detail="Cannot determine client IP")
        names = await lookup_host_names(ip)
        log.info("whoami", ip=ip, names=names)
        return {"status": "ok", "ip": ip, "names": names}

    @app.get("/api/v1/records")
    async def get_records(_: None = Depends(_check_read_auth)) -> list[dict[str, Any]]:
        store = _get_store()
        records = await store.get_records_with_expiry()
        return [r.model_dump() | {"expires_at": expires_at} for r, expires_at in records]

    @app.get("/api/v1/hosts")
    async def get_hosts(_: None = Depends(_check_read_auth)) -> list[dict[str, Any]]:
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
