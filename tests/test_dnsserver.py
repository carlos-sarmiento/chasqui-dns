"""Tests for the DNS server plugin — record resolution, forwarding, rewriting, flattening."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dnslib import QTYPE, RCODE, RR, A, CNAME, DNSHeader, DNSQuestion, DNSRecord as DnsLibRecord

from chasquidns.models import DnsRecord, RecordType
from chasquidns.plugins.dnsserver import DnsServerPlugin, _DnsEngine, QTYPE_HTTPS


@pytest.fixture
def plugin() -> DnsServerPlugin:
    p = DnsServerPlugin()
    # Create engine directly without starting UDP server
    p._engine = _DnsEngine(
        upstream_ip="8.8.8.8",
        upstream_port=53,
        forward_unmatched=True,
        flatten_cnames=True,
        log_queries=False,
        rewrite_rules={},
        cache_ttl=0,
        blocked_response_subnets=["10.99.0.0/16"],
    )
    return p


def _engine(plugin: DnsServerPlugin) -> _DnsEngine:
    """Get the engine from a plugin (convenience for tests)."""
    assert plugin._engine is not None
    return plugin._engine


def _build_query(domain: str, qtype: int = QTYPE.A) -> bytes:
    """Build a raw DNS query packet."""
    q = DnsLibRecord(
        DNSHeader(id=1234, qr=0, rd=1),
        q=DNSQuestion(domain, qtype),
    )
    return q.pack()


def _parse_reply(data: bytes) -> DnsLibRecord:
    return DnsLibRecord.parse(data)


def _make_rr_a(domain: str, ip: str, ttl: int = 60) -> RR:
    return RR(domain, QTYPE.A, rdata=A(ip), ttl=ttl)


def _make_rr_cname(domain: str, target: str, ttl: int = 0) -> RR:
    return RR(domain, QTYPE.CNAME, rdata=CNAME(target), ttl=ttl)


class TestProcessRecords:
    async def test_updates_internal_map(self, plugin: DnsServerPlugin) -> None:
        records = [
            DnsRecord(domain="app.example.com", record_type=RecordType.A, target="1.2.3.4", container_name="h/c"),
            DnsRecord(domain="web.example.com", record_type=RecordType.CNAME, target="host1", container_name="h/w"),
        ]
        await plugin.process_records(records)
        eng = _engine(plugin)
        assert "app.example.com" in eng._records
        assert "web.example.com" in eng._records
        assert eng._records["app.example.com"][0] == (RecordType.A, "1.2.3.4", "h/c")

    async def test_strips_trailing_dot(self, plugin: DnsServerPlugin) -> None:
        records = [DnsRecord(domain="app.example.com.", record_type=RecordType.A, target="1.2.3.4", container_name="h/c")]
        await plugin.process_records(records)
        assert "app.example.com" in _engine(plugin)._records

    async def test_multiple_records_same_domain(self, plugin: DnsServerPlugin) -> None:
        records = [
            DnsRecord(domain="app.example.com", record_type=RecordType.A, target="1.1.1.1", container_name="h1/c"),
            DnsRecord(domain="app.example.com", record_type=RecordType.A, target="2.2.2.2", container_name="h2/c"),
        ]
        await plugin.process_records(records)
        assert len(_engine(plugin)._records["app.example.com"]) == 2


class TestQueryHandling:
    """Tests that exercise handle_query by capturing transport.sendto calls."""

    @pytest.fixture
    def mock_transport(self, plugin: DnsServerPlugin) -> AsyncMock:
        transport = MagicMock()
        _engine(plugin).transport = transport
        return transport

    async def test_a_record_query(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.A, target="10.0.0.1", container_name="h/c"),
        ])
        query = _build_query("app.example.com", QTYPE.A)
        await _engine(plugin).handle_query(query, ("127.0.0.1", 12345))

        mock_transport.sendto.assert_called_once()
        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rdata) == "10.0.0.1"

    async def test_aaaa_returns_empty_noerror(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        query = _build_query("anything.example.com", QTYPE.AAAA)
        await _engine(plugin).handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 0

    async def test_https_returns_empty_noerror(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        query = _build_query("anything.example.com", QTYPE_HTTPS)
        await _engine(plugin).handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 0

    async def test_nxdomain_when_no_match_and_no_forward(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        _engine(plugin)._forward_unmatched = False
        query = _build_query("unknown.example.com", QTYPE.A)
        await _engine(plugin).handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NXDOMAIN

    async def test_multiple_a_records_returned(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.A, target="10.0.0.1", container_name="h1/c"),
            DnsRecord(domain="app.example.com", record_type=RecordType.A, target="10.0.0.2", container_name="h2/c"),
        ])
        query = _build_query("app.example.com", QTYPE.A)
        await _engine(plugin).handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 2
        ips = {str(rr.rdata) for rr in reply.rr}
        assert ips == {"10.0.0.1", "10.0.0.2"}

    async def test_local_a_records_are_not_filtered_when_no_subnets_configured(
        self, mock_transport: MagicMock
    ) -> None:
        eng = _DnsEngine(
            upstream_ip="8.8.8.8",
            upstream_port=53,
            forward_unmatched=True,
            flatten_cnames=True,
            log_queries=False,
            rewrite_rules={},
            cache_ttl=0,
        )
        eng.transport = mock_transport
        eng.update_records([
            ("app.example.com", RecordType.A.value, "10.99.1.10", "h/c"),
        ])

        query = _build_query("app.example.com", QTYPE.A)
        await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rdata) == "10.99.1.10"

    async def test_local_a_records_filter_configured_blocked_subnet(
        self, mock_transport: MagicMock
    ) -> None:
        eng = _DnsEngine(
            upstream_ip="8.8.8.8",
            upstream_port=53,
            forward_unmatched=True,
            flatten_cnames=True,
            log_queries=False,
            rewrite_rules={},
            cache_ttl=0,
            blocked_response_subnets=["10.99.0.0/16"],
        )
        eng.transport = mock_transport
        eng.update_records([
            ("app.example.com", RecordType.A.value, "10.99.1.10", "h/c"),
            ("app.example.com", RecordType.A.value, "192.168.1.10", "h/c"),
        ])

        query = _build_query("app.example.com", QTYPE.A)
        await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rdata) == "192.168.1.10"

    async def test_local_a_records_return_nxdomain_when_all_ips_blocked(
        self, mock_transport: MagicMock
    ) -> None:
        eng = _DnsEngine(
            upstream_ip="8.8.8.8",
            upstream_port=53,
            forward_unmatched=True,
            flatten_cnames=True,
            log_queries=False,
            rewrite_rules={},
            cache_ttl=0,
            blocked_response_subnets=["10.99.0.0/16"],
        )
        eng.transport = mock_transport
        eng.update_records([
            ("app.example.com", RecordType.A.value, "10.99.1.10", "h/c"),
        ])

        query = _build_query("app.example.com", QTYPE.A)
        await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NXDOMAIN
        assert len(reply.rr) == 0


class TestWildcardMatching:
    """Wildcard records are fallback matches ordered by domain specificity."""

    @pytest.fixture
    def mock_transport(self, plugin: DnsServerPlugin) -> MagicMock:
        transport = MagicMock()
        _engine(plugin).transport = transport
        return transport

    async def test_wildcard_a_matches_nested_subdomain_on_fast_path(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        await plugin.process_records([
            DnsRecord(
                domain="*.example.com",
                record_type=RecordType.A,
                target="10.0.0.1",
                container_name="h/c",
            ),
        ])

        handled = _engine(plugin).try_fast_reply(
            _build_query("deep.api.example.com"), ("127.0.0.1", 12345)
        )

        assert handled is True
        reply = _parse_reply(mock_transport.sendto.call_args[0][0])
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "deep.api.example.com."
        assert str(reply.rr[0].rdata) == "10.0.0.1"

    async def test_exact_record_takes_precedence_over_wildcard(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        await plugin.process_records([
            DnsRecord(
                domain="*.example.com",
                record_type=RecordType.A,
                target="10.0.0.1",
                container_name="h/wildcard",
            ),
            DnsRecord(
                domain="api.example.com",
                record_type=RecordType.A,
                target="10.0.0.2",
                container_name="h/exact",
            ),
        ])

        handled = _engine(plugin).try_fast_reply(
            _build_query("api.example.com"), ("127.0.0.1", 12345)
        )

        assert handled is True
        reply = _parse_reply(mock_transport.sendto.call_args[0][0])
        assert [str(rr.rdata) for rr in reply.rr] == ["10.0.0.2"]

    async def test_more_specific_wildcard_takes_precedence(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        await plugin.process_records([
            DnsRecord(
                domain="*.example.com",
                record_type=RecordType.A,
                target="10.0.0.1",
                container_name="h/broad",
            ),
            DnsRecord(
                domain="*.dev.example.com",
                record_type=RecordType.A,
                target="10.0.0.2",
                container_name="h/specific",
            ),
        ])

        handled = _engine(plugin).try_fast_reply(
            _build_query("deep.api.dev.example.com"),
            ("127.0.0.1", 12345),
        )

        assert handled is True
        reply = _parse_reply(mock_transport.sendto.call_args[0][0])
        assert [str(rr.rdata) for rr in reply.rr] == ["10.0.0.2"]

    async def test_wildcard_does_not_match_base_domain(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        eng = _engine(plugin)
        eng._forward_unmatched = False
        await plugin.process_records([
            DnsRecord(
                domain="*.example.com",
                record_type=RecordType.A,
                target="10.0.0.1",
                container_name="h/c",
            ),
        ])

        handled = eng.try_fast_reply(
            _build_query("example.com"), ("127.0.0.1", 12345)
        )

        assert handled is True
        reply = _parse_reply(mock_transport.sendto.call_args[0][0])
        assert reply.header.rcode == RCODE.NXDOMAIN
        assert len(reply.rr) == 0

    async def test_wildcard_cname_uses_original_query_name(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        await plugin.process_records([
            DnsRecord(
                domain="*.example.com",
                record_type=RecordType.CNAME,
                target="host1.internal",
                container_name="h/c",
            ),
        ])
        eng = _engine(plugin)

        async def mock_upstream(domain, qtype, req_id):
            return [_make_rr_a(domain, "192.168.1.10")]

        query = _build_query("api.example.com")
        assert eng.try_fast_reply(query, ("127.0.0.1", 12345)) is False
        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply = _parse_reply(mock_transport.sendto.call_args[0][0])
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "api.example.com."
        assert str(reply.rr[0].rdata) == "192.168.1.10"


class TestCnameFlattening:
    """CNAME resolution with and without flattening."""

    @pytest.fixture
    def mock_transport(self, plugin: DnsServerPlugin) -> AsyncMock:
        transport = MagicMock()
        _engine(plugin).transport = transport
        return transport

    async def test_flatten_cname_returns_a_with_original_domain(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        """With flatten_cnames=True, CNAME should resolve to A records using the original query domain."""
        _engine(plugin)._flatten_cnames = True
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.CNAME, target="host1.internal", container_name="h/c"),
        ])

        async def mock_upstream(domain, qtype, req_id):
            if domain == "host1.internal":
                return [_make_rr_a("host1.internal", "192.168.1.10")]
            return []

        eng = _engine(plugin)
        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.example.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "app.example.com."
        assert reply.rr[0].rtype == QTYPE.A
        assert str(reply.rr[0].rdata) == "192.168.1.10"

    async def test_no_flatten_returns_cname_plus_upstream(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        """With flatten_cnames=False, response should include CNAME record + upstream A records."""
        _engine(plugin)._flatten_cnames = False
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.CNAME, target="host1.internal", container_name="h/c"),
        ])

        async def mock_upstream(domain, qtype, req_id):
            if domain == "host1.internal":
                return [_make_rr_a("host1.internal", "192.168.1.10")]
            return []

        eng = _engine(plugin)
        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.example.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 2
        assert reply.rr[0].rtype == QTYPE.CNAME
        assert str(reply.rr[0].rname) == "app.example.com."
        assert str(reply.rr[0].rdata) == "host1.internal."
        assert reply.rr[1].rtype == QTYPE.A
        assert str(reply.rr[1].rdata) == "192.168.1.10"

    async def test_flatten_cname_no_upstream_ip(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        """With no upstream configured, CNAME can't be resolved — should return NXDOMAIN."""
        eng = _engine(plugin)
        eng._flatten_cnames = True
        eng._upstream_ip = ""
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.CNAME, target="host1.internal", container_name="h/c"),
        ])

        query = _build_query("app.example.com", QTYPE.A)
        await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NXDOMAIN

    async def test_flatten_cname_upstream_returns_multiple_a(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        """Multiple upstream A records should all get flattened with original domain."""
        _engine(plugin)._flatten_cnames = True
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.CNAME, target="host1.internal", container_name="h/c"),
        ])

        async def mock_upstream(domain, qtype, req_id):
            return [
                _make_rr_a("host1.internal", "192.168.1.10"),
                _make_rr_a("host1.internal", "192.168.1.11"),
            ]

        eng = _engine(plugin)
        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.example.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert len(reply.rr) == 2
        for rr in reply.rr:
            assert str(rr.rname) == "app.example.com."
            assert rr.rtype == QTYPE.A

    async def test_flatten_cname_filters_blocked_response_subnet(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        """Blocked upstream A records are dropped before flattened CNAME responses."""
        _engine(plugin)._flatten_cnames = True
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.CNAME, target="host1.internal", container_name="h/c"),
        ])

        async def mock_upstream(domain, qtype, req_id):
            return [
                _make_rr_a("host1.internal", "10.99.1.10"),
                _make_rr_a("host1.internal", "192.168.1.10"),
            ]

        eng = _engine(plugin)
        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.example.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "app.example.com."
        assert str(reply.rr[0].rdata) == "192.168.1.10"

    async def test_flatten_cname_returns_nxdomain_when_all_ips_blocked(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        """If all resolved CNAME A records are blocked, the query returns NXDOMAIN."""
        _engine(plugin)._flatten_cnames = True
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.CNAME, target="host1.internal", container_name="h/c"),
        ])

        async def mock_upstream(domain, qtype, req_id):
            return [_make_rr_a("host1.internal", "10.99.1.10")]

        eng = _engine(plugin)
        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.example.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NXDOMAIN
        assert len(reply.rr) == 0

    async def test_blocked_response_subnets_are_configurable(
        self, mock_transport: MagicMock
    ) -> None:
        """The blocked subnet list can be changed per DNS engine."""
        eng = _DnsEngine(
            upstream_ip="8.8.8.8",
            upstream_port=53,
            forward_unmatched=True,
            flatten_cnames=True,
            log_queries=False,
            rewrite_rules={},
            cache_ttl=0,
            blocked_response_subnets=["192.168.0.0/16"],
        )
        eng.transport = mock_transport
        eng.update_records([
            ("app.example.com", RecordType.CNAME.value, "host1.internal", "h/c"),
        ])

        async def mock_upstream(domain, qtype, req_id):
            return [
                _make_rr_a("host1.internal", "10.99.1.10"),
                _make_rr_a("host1.internal", "192.168.1.10"),
            ]

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.example.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rdata) == "10.99.1.10"


class TestUpstreamForwarding:
    @pytest.fixture
    def mock_transport(self, plugin: DnsServerPlugin) -> AsyncMock:
        transport = MagicMock()
        _engine(plugin).transport = transport
        return transport

    async def test_forward_unmatched_true(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        """Unmatched domain with forward_unmatched=True should forward upstream."""
        _engine(plugin)._forward_unmatched = True

        async def mock_upstream(domain, qtype, req_id):
            return [_make_rr_a(domain, "93.184.216.34")]

        eng = _engine(plugin)
        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("external.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rdata) == "93.184.216.34"

    async def test_forward_unmatched_false(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        """Unmatched domain with forward_unmatched=False should return NXDOMAIN, no upstream call."""
        eng = _engine(plugin)
        eng._forward_unmatched = False

        with patch.object(eng, "_upstream_resolve", new_callable=AsyncMock) as mock_resolve:
            query = _build_query("external.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))
            mock_resolve.assert_not_called()

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NXDOMAIN

    async def test_forward_uses_configured_upstream(self, plugin: DnsServerPlugin) -> None:
        """_upstream_resolve should use the configured IP and port."""
        eng = _engine(plugin)
        eng._upstream_ip = "1.1.1.1"
        eng._upstream_port = 5353

        with patch.object(eng, "_udp_query", new_callable=AsyncMock) as mock_udp:
            mock_udp.return_value = DnsLibRecord(DNSHeader(id=0, qr=1), q=DNSQuestion("test.com"))

            await eng._upstream_resolve("test.com", QTYPE.A, "req1")
            mock_udp.assert_awaited_once()
            _, ip, port = mock_udp.call_args[0]
            assert ip == "1.1.1.1"
            assert port == 5353


class _FakeUpstream(asyncio.DatagramProtocol):
    """A local UDP upstream that answers each query with scripted datagrams."""

    def __init__(self, respond) -> None:
        self._respond = respond
        self.queries: list[DnsLibRecord] = []
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:  # type: ignore[override]
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        query = DnsLibRecord.parse(data)
        self.queries.append(query)
        assert self.transport is not None
        for datagram in self._respond(query):
            self.transport.sendto(datagram, addr)


def _answer(query: DnsLibRecord, ip: str, *, txid: int | None = None, qname: str | None = None) -> bytes:
    reply = query.reply()
    if txid is not None:
        reply.header.id = txid
    if qname is not None:
        reply.questions = [DNSQuestion(qname, query.q.qtype)]
    reply.add_answer(RR(str(reply.q.qname), QTYPE.A, rdata=A(ip), ttl=60))
    return reply.pack()


class TestUpstreamValidation:
    """_upstream_resolve against a real local UDP upstream."""

    async def _resolve_with(self, respond, cache_ttl: int = 60):
        loop = asyncio.get_running_loop()
        transport, upstream = await loop.create_datagram_endpoint(
            lambda: _FakeUpstream(respond), local_addr=("127.0.0.1", 0)
        )
        port = transport.get_extra_info("sockname")[1]
        eng = _DnsEngine(
            upstream_ip="127.0.0.1",
            upstream_port=port,
            forward_unmatched=True,
            flatten_cnames=True,
            log_queries=False,
            rewrite_rules={},
            cache_ttl=cache_ttl,
            blocked_response_subnets=[],
        )
        try:
            result = await eng._upstream_resolve("svc.example.com", QTYPE.A, "req")
        finally:
            transport.close()
        return eng, upstream, result

    async def test_query_ids_are_random(self) -> None:
        ids = set()
        for _ in range(8):
            _, upstream, _ = await self._resolve_with(lambda q: [_answer(q, "10.0.0.1")])
            ids.add(upstream.queries[0].header.id)
        assert len(ids) > 1

    async def test_accepts_matching_reply(self) -> None:
        _, _, result = await self._resolve_with(lambda q: [_answer(q, "10.0.0.1")])
        assert [str(rr.rdata) for rr in result] == ["10.0.0.1"]

    async def test_ignores_forged_id_and_waits_for_the_real_reply(self) -> None:
        def respond(q):
            forged = _answer(q, "6.6.6.6", txid=(q.header.id + 1) % 0x10000)
            return [forged, _answer(q, "10.0.0.1")]

        eng, _, result = await self._resolve_with(respond)
        assert [str(rr.rdata) for rr in result] == ["10.0.0.1"]
        cached = eng._cache[("svc.example.com", QTYPE.A)][1]
        assert [str(rr.rdata) for rr in cached] == ["10.0.0.1"]

    async def test_ignores_reply_for_another_question(self) -> None:
        def respond(q):
            return [_answer(q, "6.6.6.6", qname="evil.example.com"), _answer(q, "10.0.0.1")]

        _, _, result = await self._resolve_with(respond)
        assert [str(rr.rdata) for rr in result] == ["10.0.0.1"]

    async def test_only_forged_replies_time_out_without_caching(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_wait_for = asyncio.wait_for

        async def short_wait_for(aw, timeout):
            return await real_wait_for(aw, timeout=0.3)

        monkeypatch.setattr("chasquidns.plugins.dnsserver.asyncio.wait_for", short_wait_for)
        eng, _, result = await self._resolve_with(
            lambda q: [_answer(q, "6.6.6.6", txid=(q.header.id + 1) % 0x10000)]
        )
        assert result == []
        assert eng._cache == {}

    async def test_error_rcode_is_not_cached(self) -> None:
        def respond(q):
            reply = q.reply()
            reply.header.rcode = RCODE.SERVFAIL
            return [reply.pack()]

        eng, _, result = await self._resolve_with(respond)
        assert result == []
        assert eng._cache == {}


class TestDomainRewriting:
    @pytest.fixture
    def mock_transport(self, plugin: DnsServerPlugin) -> AsyncMock:
        transport = MagicMock()
        _engine(plugin).transport = transport
        return transport

    async def test_exact_domain_rewrite(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        """Exact match rewrite: corp.example → lan.example."""
        eng = _engine(plugin)
        eng._rewrite_rules = {"corp.example": "lan.example"}
        eng._flatten_cnames = True

        async def mock_upstream(domain, qtype, req_id):
            if domain == "lan.example":
                return [_make_rr_a("lan.example", "5.5.5.5")]
            return []

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("corp.example", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "corp.example."
        assert str(reply.rr[0].rdata) == "5.5.5.5"

    async def test_subdomain_rewrite(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        """Subdomain rewrite: sub.corp.example → sub.lan.example."""
        eng = _engine(plugin)
        eng._rewrite_rules = {"corp.example": "lan.example"}
        eng._flatten_cnames = True

        async def mock_upstream(domain, qtype, req_id):
            if domain == "sub.lan.example":
                return [_make_rr_a("sub.lan.example", "6.6.6.6")]
            return []

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("sub.corp.example", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "sub.corp.example."
        assert str(reply.rr[0].rdata) == "6.6.6.6"

    async def test_rewrite_no_flatten_includes_cname(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        """Without flattening, rewrite should include CNAME from original → rewritten."""
        eng = _engine(plugin)
        eng._rewrite_rules = {"corp.example": "lan.example"}
        eng._flatten_cnames = False

        async def mock_upstream(domain, qtype, req_id):
            if domain == "app.lan.example":
                return [_make_rr_a("app.lan.example", "7.7.7.7")]
            return []

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.corp.example", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 2
        assert reply.rr[0].rtype == QTYPE.CNAME
        assert str(reply.rr[0].rname) == "app.corp.example."
        assert str(reply.rr[0].rdata) == "app.lan.example."
        assert reply.rr[1].rtype == QTYPE.A
        assert str(reply.rr[1].rdata) == "7.7.7.7"

    async def test_no_rewrite_when_no_match(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        """Domain not matching any rewrite rule should go through normal forwarding."""
        eng = _engine(plugin)
        eng._rewrite_rules = {"corp.example": "lan.example"}

        async def mock_upstream(domain, qtype, req_id):
            if domain == "other.com":
                return [_make_rr_a("other.com", "8.8.8.8")]
            return []

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("other.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "other.com."


class TestFlatteningAndRewritingInteraction:
    """Test combined CNAME flattening + domain rewriting."""

    @pytest.fixture
    def mock_transport(self, plugin: DnsServerPlugin) -> AsyncMock:
        transport = MagicMock()
        _engine(plugin).transport = transport
        return transport

    async def test_local_cname_to_rewritten_domain(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        eng = _engine(plugin)
        eng._flatten_cnames = True
        eng._rewrite_rules = {"corp.example": "lan.example"}
        await plugin.process_records([
            DnsRecord(domain="app.example.com", record_type=RecordType.CNAME, target="host1.corp.example", container_name="h/c"),
        ])

        async def mock_upstream(domain, qtype, req_id):
            if domain == "host1.corp.example":
                return [_make_rr_a("host1.corp.example", "10.10.10.10")]
            return []

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.example.com", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "app.example.com."
        assert str(reply.rr[0].rdata) == "10.10.10.10"

    async def test_unmatched_domain_hits_rewrite_during_forward(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        eng = _engine(plugin)
        eng._flatten_cnames = True
        eng._rewrite_rules = {"corp.example": "lan.example"}

        async def mock_upstream(domain, qtype, req_id):
            if domain == "blog.lan.example":
                return [_make_rr_a("blog.lan.example", "9.9.9.9")]
            return []

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("blog.corp.example", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert reply.header.rcode == RCODE.NOERROR
        assert len(reply.rr) == 1
        assert str(reply.rr[0].rname) == "blog.corp.example."
        assert str(reply.rr[0].rdata) == "9.9.9.9"

    async def test_rewrite_no_flatten_combined(
        self, plugin: DnsServerPlugin, mock_transport: MagicMock
    ) -> None:
        """Rewrite + no flatten: should produce CNAME original→rewritten + upstream A records."""
        eng = _engine(plugin)
        eng._flatten_cnames = False
        eng._rewrite_rules = {"corp.example": "lan.example"}

        async def mock_upstream(domain, qtype, req_id):
            if domain == "app.lan.example":
                return [_make_rr_a("app.lan.example", "3.3.3.3")]
            return []

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            query = _build_query("app.corp.example", QTYPE.A)
            await eng.handle_query(query, ("127.0.0.1", 12345))

        reply_data = mock_transport.sendto.call_args[0][0]
        reply = _parse_reply(reply_data)
        assert len(reply.rr) == 2
        assert reply.rr[0].rtype == QTYPE.CNAME
        assert str(reply.rr[0].rdata) == "app.lan.example."
        assert reply.rr[1].rtype == QTYPE.A


class TestEdgeCases:
    @pytest.fixture
    def mock_transport(self, plugin: DnsServerPlugin) -> AsyncMock:
        transport = MagicMock()
        _engine(plugin).transport = transport
        return transport

    async def test_malformed_packet_ignored(self, plugin: DnsServerPlugin, mock_transport: MagicMock) -> None:
        await _engine(plugin).handle_query(b"garbage", ("127.0.0.1", 12345))
        mock_transport.sendto.assert_not_called()

    async def test_no_transport_no_crash(self, plugin: DnsServerPlugin) -> None:
        _engine(plugin).transport = None
        await plugin.process_records([
            DnsRecord(domain="a.com", record_type=RecordType.A, target="1.1.1.1", container_name="h/c"),
        ])
        query = _build_query("a.com", QTYPE.A)
        # Should not raise even with no transport
        await _engine(plugin).handle_query(query, ("127.0.0.1", 12345))


class TestRecordTtl:
    """record_ttl sets the TTL handed out for registered names."""

    def _engine(self, transport: MagicMock, record_ttl: int | None) -> _DnsEngine:
        eng = _DnsEngine(
            upstream_ip="8.8.8.8",
            upstream_port=53,
            forward_unmatched=True,
            flatten_cnames=True,
            log_queries=False,
            rewrite_rules={},
            cache_ttl=0,
            record_ttl=record_ttl,
        )
        eng.transport = transport
        return eng

    @pytest.mark.parametrize(("record_ttl", "want"), [(None, 60), (300, 300)])
    async def test_registered_a_record_ttl(self, record_ttl: int | None, want: int) -> None:
        transport = MagicMock()
        eng = self._engine(transport, record_ttl)
        eng.update_records([
            ("app.example.com", RecordType.A.value, "192.168.1.10", "h/c"),
            ("*.wild.example.com", RecordType.A.value, "192.168.1.11", "h/c"),
        ])

        for name in ("app.example.com", "x.wild.example.com"):
            assert eng.try_fast_reply(_build_query(name, QTYPE.A), ("127.0.0.1", 12345))
            reply = _parse_reply(transport.sendto.call_args[0][0])
            assert [rr.ttl for rr in reply.rr] == [want], name

    @pytest.mark.parametrize(("record_ttl", "want"), [(None, 3600), (300, 300)])
    async def test_flattened_cname_ttl(self, record_ttl: int | None, want: int) -> None:
        transport = MagicMock()
        eng = self._engine(transport, record_ttl)
        eng.update_records([
            ("app.example.com", RecordType.CNAME.value, "host1.internal", "h1/c"),
            ("app.example.com", RecordType.CNAME.value, "host2.internal", "h2/c"),
        ])

        async def mock_upstream(domain, qtype, req_id):
            ip = {"host1.internal": "192.168.1.10", "host2.internal": "192.168.1.20"}[domain]
            return [_make_rr_a(domain, ip, ttl=3600)]

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            await eng.handle_query(_build_query("app.example.com", QTYPE.A), ("127.0.0.1", 12345))

        reply = _parse_reply(transport.sendto.call_args[0][0])
        assert sorted(str(rr.rdata) for rr in reply.rr) == ["192.168.1.10", "192.168.1.20"]
        assert [rr.ttl for rr in reply.rr] == [want, want]

    async def test_forwarded_answers_keep_upstream_ttl(self) -> None:
        transport = MagicMock()
        eng = self._engine(transport, 300)

        async def mock_upstream(domain, qtype, req_id):
            return [_make_rr_a(domain, "93.184.216.34", ttl=3600)]

        with patch.object(eng, "_upstream_resolve", side_effect=mock_upstream):
            await eng.handle_query(_build_query("example.org", QTYPE.A), ("127.0.0.1", 12345))

        reply = _parse_reply(transport.sendto.call_args[0][0])
        assert [rr.ttl for rr in reply.rr] == [3600]

    async def test_plugin_passes_record_ttl_to_engine(self) -> None:
        plugin = DnsServerPlugin()
        with patch.object(DnsServerPlugin, "_start_single_server", new=AsyncMock()):
            await plugin.configure({"workers": 1, "upstream_server_ip": "8.8.8.8", "record_ttl": 300})
        assert _engine(plugin)._record_ttl == 300


class TestWorkerShutdown:
    """Worker processes exit cleanly when the parent shuts them down."""

    def _start_worker(self):
        import multiprocessing

        from chasquidns.plugins.dnsserver import _dns_worker

        parent_conn, child_conn = multiprocessing.Pipe()
        proc = multiprocessing.Process(
            target=_dns_worker,
            args=(0, 0, "", 53, False, True, False, {}, 0, [], None, child_conn),
            daemon=True,
        )
        proc.start()
        child_conn.close()
        # A record update round-trips only once the worker's loop is running.
        parent_conn.send([("app.example.com", RecordType.A.value, "10.0.0.1", "h/c")])
        return proc, parent_conn

    def test_stop_message_exits_cleanly(self) -> None:
        proc, conn = self._start_worker()
        conn.send(None)
        proc.join(timeout=10)
        assert proc.exitcode == 0
