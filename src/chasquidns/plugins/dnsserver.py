"""DNS server plugin — full-featured DNS server using dnslib.

Supports SO_REUSEPORT multi-process mode for high throughput.

Carries forward V1 behavior:
- A/CNAME record resolution from the record store
- Exact and longest-suffix wildcard domain matching
- Upstream forwarding for unmatched queries
- Domain rewriting rules (e.g. corp.example → lan.example)
- CNAME flattening (resolve to A records via upstream)
- AAAA → empty NOERROR
- HTTPS → empty NOERROR
- Structured query logging
"""

from __future__ import annotations

import asyncio
import ipaddress
import multiprocessing
import os
import pickle
import secrets
import socket
import time
from ipaddress import IPv4Network, IPv6Network
from multiprocessing.connection import Connection
from typing import Any

from dnslib import QTYPE, RCODE, RR, A, CNAME, DNSHeader, DNSQuestion, DNSRecord as DnsLibRecord

from ..log import get_logger
from ..models import DnsRecord, RecordType
from .base import ChasquiPlugin

log = get_logger("plugins.dnsserver")

# Pre-generate request IDs from urandom for speed (avoid uuid4 syscall per query)
_REQ_ID_BATCH_SIZE = 4096
_req_id_pool: list[str] = []
_req_id_idx = 0


def _refill_req_ids() -> None:
    global _req_id_pool, _req_id_idx
    raw = os.urandom(_REQ_ID_BATCH_SIZE * 4)
    _req_id_pool = [raw[i:i + 4].hex() for i in range(0, len(raw), 4)]
    _req_id_idx = 0


def _next_req_id() -> str:
    global _req_id_idx
    if _req_id_idx >= len(_req_id_pool):
        _refill_req_ids()
    rid = _req_id_pool[_req_id_idx]
    _req_id_idx += 1
    return rid


_refill_req_ids()

# QTYPE constants not always in dnslib
QTYPE_HTTPS = 65

# Rate-limit interval for info-level query logs (seconds)
_QUERY_LOG_INTERVAL = 60
_BlockedNetwork = IPv4Network | IPv6Network

# TTL for registered A records when record_ttl is not configured
_DEFAULT_A_RECORD_TTL = 60


def _parse_blocked_response_subnets(subnets: list[str]) -> list[_BlockedNetwork]:
    return [ipaddress.ip_network(subnet) for subnet in subnets]


def _build_record_caches(
    records: list[tuple[str, str, str, str]],
    blocked_response_subnets: list[_BlockedNetwork] | None = None,
    a_record_ttl: int = _DEFAULT_A_RECORD_TTL,
) -> tuple[
    dict[str, list[tuple[RecordType, str, str]]],
    dict[str, list[RR]],
    set[str],
]:
    """Build record lookup structures from serialized record tuples.

    Args:
        records: list of (domain, record_type_value, target, container_name)

    Returns:
        (records_dict, a_record_cache, cname_domains)
    """
    blocked_response_subnets = blocked_response_subnets or []
    records_dict: dict[str, list[tuple[RecordType, str, str]]] = {}
    a_cache: dict[str, list[RR]] = {}
    cname_domains: set[str] = set()

    for domain, rtype_val, target, cname in records:
        rtype = RecordType(rtype_val)
        records_dict.setdefault(domain, []).append((rtype, target, cname))

    for domain, recs in records_dict.items():
        a_records = []
        has_cname = False
        for rec_type, target, _ in recs:
            if rec_type == RecordType.A:
                if not _is_blocked_ip(target, blocked_response_subnets):
                    a_records.append(RR(domain, QTYPE.A, rdata=A(target), ttl=a_record_ttl))
            elif rec_type == RecordType.CNAME:
                has_cname = True
        if has_cname:
            cname_domains.add(domain)
        if a_records:
            a_cache[domain] = a_records

    return records_dict, a_cache, cname_domains


def _is_blocked_ip(ip: str, blocked_response_subnets: list[_BlockedNetwork]) -> bool:
    if not blocked_response_subnets:
        return False

    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False

    return any(address in subnet for subnet in blocked_response_subnets)


def _serialize_records(records: list[DnsRecord]) -> list[tuple[str, str, str, str]]:
    """Serialize DnsRecord list to pickle-safe tuples."""
    return [
        (r.domain.rstrip("."), r.record_type.value, r.target, r.container_name)
        for r in records
    ]


# ── Worker process ────────────────────────────────────────────────


def _create_reuseport_socket(port: int) -> socket.socket:
    """Create a UDP socket with SO_REUSEPORT and large buffers."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * 1024 * 1024)
    sock.setblocking(False)
    sock.bind(("0.0.0.0", port))
    return sock


def _dns_worker(
    worker_id: int,
    port: int,
    upstream_ip: str,
    upstream_port: int,
    forward_unmatched: bool,
    flatten_cnames: bool,
    log_queries: bool,
    rewrite_rules: dict[str, str],
    cache_ttl: int,
    blocked_response_subnets: list[str],
    record_ttl: int | None,
    pipe: Connection,
) -> None:
    """DNS worker process entry point. Runs its own event loop."""
    # Each worker gets its own DnsEngine and event loop
    engine = _DnsEngine(
        upstream_ip=upstream_ip,
        upstream_port=upstream_port,
        forward_unmatched=forward_unmatched,
        flatten_cnames=flatten_cnames,
        log_queries=log_queries,
        rewrite_rules=rewrite_rules,
        cache_ttl=cache_ttl,
        blocked_response_subnets=blocked_response_subnets,
        record_ttl=record_ttl,
    )

    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # Create SO_REUSEPORT socket
        sock = _create_reuseport_socket(port)

        class _Protocol(asyncio.DatagramProtocol):
            def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
                engine.transport = transport

            def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
                if not engine.try_fast_reply(data, addr):
                    asyncio.ensure_future(engine.handle_query(data, addr))

        transport, _ = await loop.create_datagram_endpoint(
            _Protocol, sock=sock,
        )

        # Watch pipe for record updates. A None message or a closed pipe
        # means the parent is shutting down; finishing _run (rather than
        # stopping the loop under it) lets asyncio.run return cleanly.
        pipe_fd = pipe.fileno()
        stopped = asyncio.Event()

        def _on_pipe_readable() -> None:
            try:
                if pipe.poll(0):
                    msg = pipe.recv()
                    if msg is None:
                        stopped.set()
                        return
                    engine.update_records(msg)
            except (EOFError, OSError):
                stopped.set()

        loop.add_reader(pipe_fd, _on_pipe_readable)

        await stopped.wait()
        loop.remove_reader(pipe_fd)
        transport.close()

    asyncio.run(_run())


# ── DNS Engine (shared logic for both single-process and worker mode) ─


class _DnsEngine:
    """Core DNS resolution logic, used by both the plugin and worker processes."""

    def __init__(
        self,
        upstream_ip: str,
        upstream_port: int,
        forward_unmatched: bool,
        flatten_cnames: bool,
        log_queries: bool,
        rewrite_rules: dict[str, str],
        cache_ttl: int,
        blocked_response_subnets: list[str] | None = None,
        record_ttl: int | None = None,
    ) -> None:
        self._upstream_ip = upstream_ip
        self._upstream_port = upstream_port
        self._forward_unmatched = forward_unmatched
        self._flatten_cnames = flatten_cnames
        self._log_queries = log_queries
        self._rewrite_rules = rewrite_rules
        self._cache_ttl = cache_ttl
        self._record_ttl = record_ttl
        self._blocked_response_subnets = _parse_blocked_response_subnets(
            blocked_response_subnets if blocked_response_subnets is not None else []
        )
        self._cache: dict[tuple[str, int], tuple[float, list[RR]]] = {}
        self._records: dict[str, list[tuple[RecordType, str, str]]] = {}
        self._a_record_cache: dict[str, list[RR]] = {}
        self._cname_domains: set[str] = set()
        self._query_log_state: dict[tuple[str, int], tuple[str, float]] = {}
        self.transport: asyncio.DatagramTransport | None = None

    def update_records(self, serialized: list[tuple[str, str, str, str]]) -> None:
        """Rebuild caches from serialized record tuples."""
        self._records, self._a_record_cache, self._cname_domains = (
            _build_record_caches(
                serialized,
                self._blocked_response_subnets,
                self._record_ttl or _DEFAULT_A_RECORD_TTL,
            )
        )

    def _find_matching_domain(self, qname: str) -> str | None:
        """Return the most specific local domain matching a query name."""
        if qname in self._records:
            return qname

        labels = qname.split(".")
        for index in range(1, len(labels)):
            wildcard_domain = "*." + ".".join(labels[index:])
            if wildcard_domain in self._records:
                return wildcard_domain

        return None

    def _get_cached_a_records(
        self, qname: str, matched_domain: str | None
    ) -> list[RR] | None:
        """Return cached A records, synthesizing wildcard owners for the query."""
        if matched_domain is None:
            return None

        cached_a = self._a_record_cache.get(matched_domain)
        if cached_a is None or matched_domain == qname:
            return cached_a

        return [
            RR(
                qname,
                QTYPE.A,
                rclass=rr.rclass,
                rdata=A(str(rr.rdata)),
                ttl=rr.ttl,
            )
            for rr in cached_a
        ]

    def try_fast_reply(self, data: bytes, addr: tuple[str, int]) -> bool:
        """Synchronous fast path for A queries hitting the local cache."""
        try:
            request = DnsLibRecord.parse(data)
        except Exception:
            return True

        if not request.questions:
            return True

        q = request.questions[0]
        qtype = q.qtype

        if qtype != QTYPE.A:
            return False

        qname = str(q.qname).rstrip(".")
        matched_domain = self._find_matching_domain(qname)
        cached_a = self._get_cached_a_records(qname, matched_domain)

        if cached_a is None:
            if matched_domain in self._cname_domains:
                return False
            if matched_domain is not None:
                reply = request.reply()
                reply.header.rcode = RCODE.NXDOMAIN
                self._send_reply(reply, addr)
                return True
            if self._forward_unmatched:
                return False
            reply = request.reply()
            reply.header.rcode = RCODE.NXDOMAIN
            self._send_reply(reply, addr)
            return True

        reply = request.reply()
        for rr in cached_a:
            reply.add_answer(rr)
        reply.header.rcode = RCODE.NOERROR
        self._send_reply(reply, addr)
        return True

    async def handle_query(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            request = DnsLibRecord.parse(data)
        except Exception:
            return

        if not request.questions:
            return

        q = request.questions[0]
        qname = str(q.qname).rstrip(".")
        qtype = q.qtype
        logging = self._log_queries
        request_id = _next_req_id() if logging else ""

        reply = request.reply()

        if qtype == QTYPE.AAAA:
            reply.header.rcode = RCODE.NOERROR
            self._send_reply(reply, addr)
            return

        if qtype == QTYPE_HTTPS:
            reply.header.rcode = RCODE.NOERROR
            self._send_reply(reply, addr)
            return

        if qtype not in (QTYPE.A, QTYPE.CNAME):
            answers = await self._forward_query(qname, qtype, request_id)
            if answers:
                for rr in answers:
                    reply.add_answer(rr)
            else:
                reply.header.rcode = RCODE.NXDOMAIN
            self._send_reply(reply, addr)
            return

        matched_domain = self._find_matching_domain(qname)
        cached_a = self._get_cached_a_records(qname, matched_domain)
        if cached_a is not None:
            for rr in cached_a:
                reply.add_answer(rr)

        if matched_domain in self._cname_domains:
            records = self._records.get(matched_domain)
            if records:
                for rec_type, target, _ in records:
                    if rec_type == RecordType.CNAME:
                        rrs = await self._resolve_cname(qname, target, request_id)
                        for rr in rrs:
                            reply.add_answer(rr)

        has_local = matched_domain is not None
        if not has_local and self._forward_unmatched:
            answers = await self._forward_query(qname, qtype, request_id)
            if answers:
                for rr in answers:
                    reply.add_answer(rr)

        if not reply.rr:
            reply.header.rcode = RCODE.NXDOMAIN
        else:
            reply.header.rcode = RCODE.NOERROR

        self._send_reply(reply, addr)

    def _send_reply(self, reply: DnsLibRecord, addr: tuple[str, int]) -> None:
        if self.transport:
            self.transport.sendto(reply.pack(), addr)

    def _log_query_info(self, domain: str, qtype: int, rcode: str) -> None:
        if not self._log_queries:
            return
        now = time.monotonic()
        key = (domain, qtype)
        prev = self._query_log_state.get(key)
        status_changed = prev is None or prev[0] != rcode
        interval_elapsed = prev is None or (now - prev[1]) >= _QUERY_LOG_INTERVAL
        if status_changed or interval_elapsed:
            qtype_name = QTYPE.get(qtype, str(qtype))
            extra = {}
            if prev is not None and status_changed:
                extra["previous_status"] = prev[0]
            log.info("dns.query", domain=domain, type=qtype_name, status=rcode, **extra)
            self._query_log_state[key] = (rcode, now)

    async def _forward_query(self, domain: str, qtype: int, request_id: str) -> list[RR]:
        if not self._forward_unmatched or not self._upstream_ip:
            return []

        rewritten_domain = None
        for source_domain, target_domain in self._rewrite_rules.items():
            if domain == source_domain or domain.endswith("." + source_domain):
                rewritten_domain = domain.replace(source_domain, target_domain)
                break

        if rewritten_domain:
            return await self._forward_rewritten_query(domain, rewritten_domain, qtype, request_id)

        return self._filter_blocked_a_records(
            await self._upstream_resolve(domain, qtype, request_id)
        )

    async def _forward_rewritten_query(
        self, original: str, rewritten: str, qtype: int, request_id: str
    ) -> list[RR]:
        upstream_answers = await self._upstream_resolve(rewritten, qtype, request_id)
        upstream_answers = self._filter_blocked_a_records(upstream_answers)
        if not upstream_answers:
            return []

        results: list[RR] = []
        if not self._flatten_cnames:
            results.append(RR(original, QTYPE.CNAME, rdata=CNAME(rewritten), ttl=0))

        for rr in upstream_answers:
            if self._flatten_cnames:
                if rr.rtype == QTYPE.A:
                    results.append(RR(original, QTYPE.A, rdata=rr.rdata, ttl=rr.ttl))
            else:
                results.append(rr)

        return results

    async def _resolve_cname(self, original: str, target: str, request_id: str) -> list[RR]:
        results: list[RR] = []

        if self._upstream_ip:
            upstream = await self._upstream_resolve(target, QTYPE.A, request_id)
            upstream = self._filter_blocked_a_records(upstream)
            if upstream and not self._flatten_cnames:
                results.append(RR(original, QTYPE.CNAME, rdata=CNAME(target), ttl=0))
            for rr in upstream:
                if self._flatten_cnames:
                    if rr.rtype == QTYPE.A:
                        ttl = self._record_ttl or rr.ttl
                        results.append(RR(original, QTYPE.A, rdata=rr.rdata, ttl=ttl))
                else:
                    results.append(rr)

        return results

    def _filter_blocked_a_records(self, records: list[RR]) -> list[RR]:
        if not self._blocked_response_subnets:
            return records

        return [
            rr
            for rr in records
            if rr.rtype != QTYPE.A
            or not _is_blocked_ip(str(rr.rdata), self._blocked_response_subnets)
        ]

    async def _upstream_resolve(self, domain: str, qtype: int, request_id: str) -> list[RR]:
        if not self._upstream_ip:
            return []

        if self._cache_ttl > 0:
            cache_key = (domain, qtype)
            cached = self._cache.get(cache_key)
            if cached is not None:
                expiry, records = cached
                if time.monotonic() < expiry:
                    return records
                else:
                    del self._cache[cache_key]

        try:
            q = DnsLibRecord(
                DNSHeader(id=secrets.randbelow(0x10000), qr=0, rd=1),
                q=DNSQuestion(domain, qtype),
            )

            response = await asyncio.wait_for(
                self._udp_query(q, self._upstream_ip, self._upstream_port),
                timeout=5.0,
            )
            if response.header.rcode != RCODE.NOERROR:
                return []
            results = list(response.rr)

            if results and self._cache_ttl > 0:
                self._cache[(domain, qtype)] = (time.monotonic() + self._cache_ttl, results)

            return results
        except asyncio.TimeoutError:
            return []
        except Exception as e:
            log.error("dns.upstream_error", request_id=request_id, domain=domain, error=str(e))
            return []

    @staticmethod
    def _matches_query(query: DnsLibRecord, data: bytes) -> DnsLibRecord | None:
        """Parse data as the reply to query, or return None if it is not one.

        A reply must carry the query's ID, be marked as a response, and echo
        the query's single question. Anything else (a stray or forged
        datagram) is ignored rather than answered.
        """
        try:
            response = DnsLibRecord.parse(data)
        except Exception:
            return None
        if response.header.id != query.header.id or response.header.qr != 1:
            return None
        if len(response.questions) != 1:
            return None
        asked, echoed = query.questions[0], response.questions[0]
        if (
            str(echoed.qname).lower() != str(asked.qname).lower()
            or echoed.qtype != asked.qtype
            or echoed.qclass != asked.qclass
        ):
            return None
        return response

    @staticmethod
    async def _udp_query(query: DnsLibRecord, ip: str, port: int) -> DnsLibRecord:
        """Send query to ip:port and wait for its matching reply.

        The socket is connected to the upstream, so the kernel drops datagrams
        from any other address, and it uses a fresh random source port for
        each query. Datagrams that do not match the query are discarded and
        the wait continues; the caller's timeout bounds it.
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[DnsLibRecord] = loop.create_future()
        data = query.pack()

        class _UdpClient(asyncio.DatagramProtocol):
            def __init__(self) -> None:
                self.transport: asyncio.DatagramTransport | None = None

            def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
                self.transport = transport
                transport.sendto(data)

            def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
                if fut.done():
                    return
                response = _DnsEngine._matches_query(query, data)
                if response is None:
                    log.warning("dns.upstream_mismatched_reply", upstream=f"{ip}:{port}", source=f"{addr[0]}:{addr[1]}")
                    return
                fut.set_result(response)
                if self.transport:
                    self.transport.close()

            def error_received(self, exc: Exception) -> None:
                if not fut.done():
                    fut.set_exception(exc)
                if self.transport:
                    self.transport.close()

            def connection_lost(self, exc: Exception | None) -> None:
                if not fut.done():
                    fut.set_exception(exc or ConnectionError("connection lost"))

        transport, _ = await loop.create_datagram_endpoint(
            _UdpClient, remote_addr=(ip, port)
        )
        try:
            return await fut
        finally:
            transport.close()

# ── Plugin (main process) ────────────────────────────────────────


class DnsServerPlugin(ChasquiPlugin):
    """Full DNS server plugin using dnslib with UDP transport.

    Supports multi-process mode via SO_REUSEPORT for high throughput.
    """

    @property
    def name(self) -> str:
        return "dnsserver"

    def __init__(self) -> None:
        self._port: int = 5053
        self._workers_count: int = 0
        self._engine: _DnsEngine | None = None
        self._worker_procs: list[multiprocessing.Process] = []
        self._worker_pipes: list[Connection] = []
        self._last_serialized: list[tuple[str, str, str, str]] | None = None
        self._server_task: asyncio.Task[None] | None = None

    async def configure(self, config: dict) -> None:
        self._port = config.get("port", 5053)
        workers = config.get("workers", 0)
        if workers == 0:
            workers = os.cpu_count() or 4

        upstream_ip = config.get("upstream_server_ip", "")
        upstream_port = config.get("upstream_server_port", 53)
        forward_unmatched = config.get("forward_unmatched", True)
        flatten_cnames = config.get("flatten_cnames", True)
        log_queries = config.get("log_queries", False)
        rewrite_rules = config.get("rewritten_domains", {})
        cache_ttl = config.get("upstream_cache_ttl", 0)
        blocked_response_subnets = config.get("blocked_response_subnets", [])
        _parse_blocked_response_subnets(blocked_response_subnets)
        record_ttl = config.get("record_ttl")

        log.info(
            "DNS server configuring",
            port=self._port,
            workers=workers,
            upstream=f"{upstream_ip}:{upstream_port}" if upstream_ip else "none",
            forward_unmatched=forward_unmatched,
            flatten_cnames=flatten_cnames,
            rewrites=list(rewrite_rules.keys()),
            blocked_response_subnets=blocked_response_subnets,
            record_ttl=record_ttl,
        )

        if workers <= 1:
            # Single-process mode — run DNS engine in the main process
            self._workers_count = 0
            self._engine = _DnsEngine(
                upstream_ip=upstream_ip,
                upstream_port=upstream_port,
                forward_unmatched=forward_unmatched,
                flatten_cnames=flatten_cnames,
                log_queries=log_queries,
                rewrite_rules=rewrite_rules,
                cache_ttl=cache_ttl,
                blocked_response_subnets=blocked_response_subnets,
                record_ttl=record_ttl,
            )
            self._server_task = asyncio.create_task(self._start_single_server())
        else:
            # Multi-process mode — spawn worker processes
            self._workers_count = workers
            for i in range(workers):
                parent_conn, child_conn = multiprocessing.Pipe()
                proc = multiprocessing.Process(
                    target=_dns_worker,
                    args=(
                        i,
                        self._port,
                        upstream_ip,
                        upstream_port,
                        forward_unmatched,
                        flatten_cnames,
                        log_queries,
                        rewrite_rules,
                        cache_ttl,
                        blocked_response_subnets,
                        record_ttl,
                        child_conn,
                    ),
                    daemon=True,
                    name=f"dns-worker-{i}",
                )
                proc.start()
                child_conn.close()  # Parent doesn't need the child end
                self._worker_procs.append(proc)
                self._worker_pipes.append(parent_conn)
            log.info("DNS workers started", count=workers, port=self._port)

    async def _start_single_server(self) -> None:
        """Single-process mode: bind UDP socket with SO_REUSEPORT and serve."""
        assert self._engine is not None
        loop = asyncio.get_running_loop()
        engine = self._engine

        class _Protocol(asyncio.DatagramProtocol):
            def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
                engine.transport = transport
                sock = transport.get_extra_info("socket")
                if sock is not None:
                    try:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * 1024 * 1024)
                    except OSError:
                        pass

            def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
                if not engine.try_fast_reply(data, addr):
                    asyncio.ensure_future(engine.handle_query(data, addr))

        transport, _ = await loop.create_datagram_endpoint(
            _Protocol,
            local_addr=("0.0.0.0", self._port),
        )
        log.info("DNS server listening", port=self._port, mode="single")

    async def process_records(self, records: list[DnsRecord]) -> None:
        """Update records in the engine or push to worker processes."""
        serialized = _serialize_records(records)
        self._last_serialized = serialized

        if self._engine is not None:
            # Single-process mode
            self._engine.update_records(serialized)
        else:
            # Multi-process mode — push to all workers
            for pipe in self._worker_pipes:
                try:
                    pipe.send(serialized)
                except (BrokenPipeError, OSError):
                    pass

        log.debug("dns records updated", domains=len(set(r[0] for r in serialized)))

    async def shutdown(self) -> None:
        # Signal workers to stop
        for pipe in self._worker_pipes:
            try:
                pipe.send(None)
            except (BrokenPipeError, OSError):
                pass

        # Wait briefly for graceful exit, then terminate
        for proc in self._worker_procs:
            proc.join(timeout=2)
            if proc.is_alive():
                proc.terminate()

        if self._server_task:
            self._server_task.cancel()

        log.info("DNS server stopped")
