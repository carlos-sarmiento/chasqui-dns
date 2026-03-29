"""DNS server plugin — full-featured DNS server using dnslib.

Carries forward V1 behavior:
- A/CNAME record resolution from the record store
- Upstream forwarding for unmatched queries
- Domain rewriting rules (e.g. corp.example → lan.example)
- CNAME flattening (resolve to A records via upstream)
- AAAA → empty NOERROR
- HTTPS → empty NOERROR
- Structured query logging
"""

from __future__ import annotations

import asyncio
import socket
import time
import uuid
from typing import Any

from dnslib import QTYPE, RCODE, RR, A, CNAME, DNSHeader, DNSQuestion, DNSRecord as DnsLibRecord

from ..log import get_logger
from ..models import DnsRecord, RecordType
from .base import ChasquiPlugin

log = get_logger("plugins.dnsserver")

# QTYPE constants not always in dnslib
QTYPE_HTTPS = 65

# Rate-limit interval for info-level query logs (seconds)
_QUERY_LOG_INTERVAL = 60


class DnsServerPlugin(ChasquiPlugin):
    """Full DNS server plugin using dnslib with UDP transport."""

    @property
    def name(self) -> str:
        return "dnsserver"

    def __init__(self) -> None:
        self._port: int = 5053
        self._upstream_ip: str = ""
        self._upstream_port: int = 53
        self._forward_unmatched: bool = True
        self._flatten_cnames: bool = True
        self._log_queries: bool = False
        self._rewrite_rules: dict[str, str] = {}
        self._cache_ttl: int = 0
        # (domain, qtype) → (expiry_monotonic, answer_records)
        self._cache: dict[tuple[str, int], tuple[float, list[RR]]] = {}
        # domain → list of (record_type, target, container_info)
        self._records: dict[str, list[tuple[RecordType, str, str]]] = {}
        self._server_task: asyncio.Task[None] | None = None
        self._transport: asyncio.DatagramTransport | None = None
        # (domain, qtype) → (rcode_name, last_info_log_time)
        self._query_log_state: dict[tuple[str, int], tuple[str, float]] = {}

    async def configure(self, config: dict) -> None:
        self._port = config.get("port", 5053)
        self._upstream_ip = config.get("upstream_server_ip", "")
        self._upstream_port = config.get("upstream_server_port", 53)
        self._forward_unmatched = config.get("forward_unmatched", True)
        self._flatten_cnames = config.get("flatten_cnames", True)
        self._log_queries = config.get("log_queries", False)
        self._rewrite_rules = config.get("rewritten_domains", {})
        self._cache_ttl = config.get("upstream_cache_ttl", 0)

        log.info(
            "DNS server configuring",
            port=self._port,
            upstream=f"{self._upstream_ip}:{self._upstream_port}" if self._upstream_ip else "none",
            forward_unmatched=self._forward_unmatched,
            flatten_cnames=self._flatten_cnames,
            rewrites=list(self._rewrite_rules.keys()),
        )

        self._server_task = asyncio.create_task(self._start_server())

    async def _start_server(self) -> None:
        loop = asyncio.get_running_loop()

        class _Protocol(asyncio.DatagramProtocol):
            def __init__(self, plugin: DnsServerPlugin) -> None:
                self.plugin = plugin

            def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
                self.plugin._transport = transport

            def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
                asyncio.ensure_future(self.plugin._handle_query(data, addr))

        transport, _ = await loop.create_datagram_endpoint(
            lambda: _Protocol(self),
            local_addr=("0.0.0.0", self._port),
        )
        log.info("DNS server listening", port=self._port)

    async def _handle_query(self, data: bytes, addr: tuple[str, int]) -> None:
        request_id = uuid.uuid4().hex[:8]
        try:
            request = DnsLibRecord.parse(data)
        except Exception:
            return

        if not request.questions:
            return

        q = request.questions[0]
        qname = str(q.qname).rstrip(".")
        qtype = q.qtype
        qtype_name = QTYPE.get(qtype, str(qtype))

        if self._log_queries:
            log.debug("dns.query", request_id=request_id, domain=qname, type=qtype_name, client=addr[0])

        reply = request.reply()

        # AAAA → empty NOERROR
        if qtype == QTYPE.AAAA:
            if self._log_queries:
                log.debug("dns.aaaa_empty", request_id=request_id, domain=qname)
            reply.header.rcode = RCODE.NOERROR
            self._send_reply(reply, addr)
            self._log_query_info(qname, qtype, "NOERROR")
            return

        # HTTPS (type 65) → empty NOERROR
        if qtype == QTYPE_HTTPS:
            if self._log_queries:
                log.debug("dns.https_empty", request_id=request_id, domain=qname)
            reply.header.rcode = RCODE.NOERROR
            self._send_reply(reply, addr)
            self._log_query_info(qname, qtype, "NOERROR")
            return

        # Only handle A and CNAME from our store; forward everything else
        if qtype not in (QTYPE.A, QTYPE.CNAME):
            if self._log_queries:
                log.debug("dns.forward_other_type", request_id=request_id, domain=qname, type=qtype_name)
            answers = await self._forward_query(qname, qtype, request_id)
            if answers:
                for rr in answers:
                    reply.add_answer(rr)
                rcode = "NOERROR"
            else:
                reply.header.rcode = RCODE.NXDOMAIN
                rcode = "NXDOMAIN"
            self._send_reply(reply, addr)
            self._log_query_info(qname, qtype, rcode)
            return

        # Check our records
        records = self._records.get(qname)
        if records:
            for rec_type, target, container_info in records:
                if self._log_queries:
                    log.debug("dns.match", request_id=request_id, domain=qname, target=target, container=container_info)

                if rec_type == RecordType.CNAME:
                    rrs = await self._resolve_cname(qname, target, request_id)
                    for rr in rrs:
                        reply.add_answer(rr)
                elif rec_type == RecordType.A:
                    reply.add_answer(RR(qname, QTYPE.A, rdata=A(target), ttl=60))
        elif self._forward_unmatched:
            if self._log_queries:
                log.debug("dns.forward_unmatched", request_id=request_id, domain=qname)
            answers = await self._forward_query(qname, qtype, request_id)
            if answers:
                for rr in answers:
                    reply.add_answer(rr)

        if not reply.rr:
            if self._log_queries:
                log.debug("dns.nxdomain", request_id=request_id, domain=qname)
            reply.header.rcode = RCODE.NXDOMAIN
            rcode = "NXDOMAIN"
        else:
            reply.header.rcode = RCODE.NOERROR
            rcode = "NOERROR"

        self._send_reply(reply, addr)
        self._log_query_info(qname, qtype, rcode)

    def _log_query_info(self, domain: str, qtype: int, rcode: str) -> None:
        """Log query at info level on status change or once per minute."""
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

    def _send_reply(self, reply: DnsLibRecord, addr: tuple[str, int]) -> None:
        if self._transport:
            self._transport.sendto(reply.pack(), addr)

    async def _forward_query(self, domain: str, qtype: int, request_id: str) -> list[RR]:
        """Forward a query upstream, handling domain rewriting."""
        if not self._forward_unmatched or not self._upstream_ip:
            return []

        # Check for domain rewriting
        rewritten_domain = None
        for source_domain, target_domain in self._rewrite_rules.items():
            if domain == source_domain or domain.endswith("." + source_domain):
                rewritten_domain = domain.replace(source_domain, target_domain)
                if self._log_queries:
                    log.debug("dns.rewrite", request_id=request_id, original=domain, rewritten=rewritten_domain)
                break

        if rewritten_domain:
            return await self._forward_rewritten_query(domain, rewritten_domain, qtype, request_id)

        # Straight forward
        return await self._upstream_resolve(domain, qtype, request_id)

    async def _forward_rewritten_query(
        self, original: str, rewritten: str, qtype: int, request_id: str
    ) -> list[RR]:
        """Forward with domain rewriting + optional CNAME flattening."""
        upstream_answers = await self._upstream_resolve(rewritten, qtype, request_id)
        if not upstream_answers:
            return []

        results: list[RR] = []
        if not self._flatten_cnames:
            results.append(RR(original, QTYPE.CNAME, rdata=CNAME(rewritten), ttl=0))

        for rr in upstream_answers:
            if self._flatten_cnames:
                # Replace the domain name with original in A records
                if rr.rtype == QTYPE.A:
                    results.append(RR(original, QTYPE.A, rdata=rr.rdata, ttl=rr.ttl))
            else:
                results.append(rr)

        return results

    async def _resolve_cname(self, original: str, target: str, request_id: str) -> list[RR]:
        """Resolve a CNAME, optionally flattening to A records."""
        results: list[RR] = []

        if not self._flatten_cnames:
            results.append(RR(original, QTYPE.CNAME, rdata=CNAME(target), ttl=0))

        if self._upstream_ip:
            upstream = await self._upstream_resolve(target, QTYPE.A, request_id)
            if self._log_queries:
                log.debug("dns.cname_resolve", request_id=request_id, original=original, target=target, answers=len(upstream))

            for rr in upstream:
                if self._flatten_cnames:
                    if rr.rtype == QTYPE.A:
                        results.append(RR(original, QTYPE.A, rdata=rr.rdata, ttl=rr.ttl))
                else:
                    results.append(rr)

        return results

    async def _upstream_resolve(self, domain: str, qtype: int, request_id: str) -> list[RR]:
        """Send a DNS query upstream and parse the response."""
        if not self._upstream_ip:
            return []

        # Check cache
        if self._cache_ttl > 0:
            cache_key = (domain, qtype)
            cached = self._cache.get(cache_key)
            if cached is not None:
                expiry, records = cached
                if time.monotonic() < expiry:
                    if self._log_queries:
                        log.debug("dns.cache_hit", request_id=request_id, domain=domain)
                    return records
                else:
                    del self._cache[cache_key]

        try:
            # Build DNS query packet
            q = DnsLibRecord(
                DNSHeader(id=0, qr=0, rd=1),
                q=DNSQuestion(domain, qtype),
            )
            query_data = q.pack()

            loop = asyncio.get_running_loop()
            response_data = await asyncio.wait_for(
                self._udp_query(query_data, self._upstream_ip, self._upstream_port),
                timeout=5.0,
            )

            response = DnsLibRecord.parse(response_data)
            results = list(response.rr)

            # Cache positive results only
            if results and self._cache_ttl > 0:
                self._cache[(domain, qtype)] = (time.monotonic() + self._cache_ttl, results)

            return results
        except asyncio.TimeoutError:
            if self._log_queries:
                log.warning("dns.upstream_timeout", request_id=request_id, domain=domain)
            return []
        except Exception as e:
            log.error("dns.upstream_error", request_id=request_id, domain=domain, error=str(e))
            return []

    @staticmethod
    async def _udp_query(data: bytes, ip: str, port: int) -> bytes:
        """Send a UDP DNS query and receive the response."""
        loop = asyncio.get_running_loop()

        def _sync_query() -> bytes:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(5)
            try:
                sock.sendto(data, (ip, port))
                response, _ = sock.recvfrom(4096)
                return response
            finally:
                sock.close()

        return await loop.run_in_executor(None, _sync_query)

    async def process_records(self, records: list[DnsRecord]) -> None:
        """Update the internal record map from the aggregated record store."""
        new_records: dict[str, list[tuple[RecordType, str, str]]] = {}
        for r in records:
            domain = r.domain.rstrip(".")
            if domain not in new_records:
                new_records[domain] = []
            new_records[domain].append((r.record_type, r.target, r.container_name))

        self._records = new_records
        log.debug("dns records updated", domains=len(new_records))

    async def shutdown(self) -> None:
        if self._transport:
            self._transport.close()
        if self._server_task:
            self._server_task.cancel()
        log.info("DNS server stopped")
