"""Zone file writer plugin — writes formatted zone file on record changes."""

from __future__ import annotations

from pathlib import Path

from ..log import get_logger
from ..models import DnsRecord
from .base import ChasquiPlugin

log = get_logger("plugins.zone_file")


class ZoneFilePlugin(ChasquiPlugin):
    @property
    def name(self) -> str:
        return "dns_zone_file"

    def __init__(self) -> None:
        self._target_file: str = ""
        self._allow_duplicates: bool = True
        self._last_content: str = ""

    async def configure(self, config: dict) -> None:
        self._target_file = config["target_file"]
        self._allow_duplicates = config["allow_duplicates"]
        log.info("zone file plugin configured", target=self._target_file)

    async def process_records(self, records: list[DnsRecord]) -> None:
        content = self._format_zone(records)
        if content == self._last_content:
            return

        self._last_content = content
        try:
            Path(self._target_file).parent.mkdir(parents=True, exist_ok=True)
            Path(self._target_file).write_text(content)
            log.info("zone file written", path=self._target_file, records=len(records))
        except Exception as e:
            log.error("zone file write failed", path=self._target_file, error=str(e))

    def _format_zone(self, records: list[DnsRecord]) -> str:
        """Format records as a zone file, grouped by host, sorted by domain."""
        if not records:
            return "; ChasquiDNS zone file — no records\n"

        # Group by host_id (falls back to container prefix or source)
        groups: dict[str, list[DnsRecord]] = {}
        for r in records:
            if r.host_id:
                host = r.host_id
            elif "/" in r.container_name:
                host = r.container_name.split("/")[0]
            else:
                host = r.source.value if r.source else "unknown"
            groups.setdefault(host, []).append(r)

        # Find column widths for padding
        all_domains = [r.domain for r in records]
        all_types = [r.record_type.value for r in records]
        all_targets = [r.target for r in records]
        max_domain = max(len(d) for d in all_domains) if all_domains else 10
        max_type = max(len(t) for t in all_types) if all_types else 5
        max_target = max(len(t) for t in all_targets) if all_targets else 10

        seen: set[tuple[str, str, str]] = set()
        lines = ["; ChasquiDNS zone file", f"; {len(records)} records", ""]

        for host in sorted(groups.keys()):
            lines.append(f"; === {host} ===")
            host_records = sorted(groups[host], key=lambda r: r.domain)
            for r in host_records:
                key = (r.domain, r.record_type.value, r.target)
                if not self._allow_duplicates and key in seen:
                    continue
                seen.add(key)
                source_tag = r.source.value if r.source else "unknown"
                comment_parts = [source_tag]
                if r.description:
                    comment_parts.append(r.description)
                comment = "  ; " + " | ".join(comment_parts)
                lines.append(
                    f"{r.domain:<{max_domain}}  {r.record_type.value:<{max_type}}  {r.target:<{max_target}}{comment}"
                )
            lines.append("")

        return "\n".join(lines) + "\n"
