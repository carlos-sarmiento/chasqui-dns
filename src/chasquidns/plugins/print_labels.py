"""Print labels plugin — dumps all record labels to file or stdout."""

from __future__ import annotations

import sys
from pathlib import Path

from ..log import get_logger
from ..models import DnsRecord
from .base import ChasquiPlugin

log = get_logger("plugins.print_labels")


class PrintLabelsPlugin(ChasquiPlugin):
    @property
    def name(self) -> str:
        return "print_all_labels"

    def __init__(self) -> None:
        self._target_file: str = ""
        self._run_once: bool = False
        self._has_run: bool = False

    async def configure(self, config: dict) -> None:
        self._target_file = config.get("target_file", "")
        self._run_once = config.get("run_once", False)
        log.info("print labels plugin configured", target=self._target_file or "stdout", run_once=self._run_once)

    async def process_records(self, records: list[DnsRecord]) -> None:
        if self._run_once and self._has_run:
            return
        self._has_run = True

        lines = [f"=== ChasquiDNS Labels ({len(records)} records) ===", ""]
        for r in sorted(records, key=lambda r: r.domain):
            lines.append(f"[{r.container_name or r.source}] {r.domain}")
            for k, v in sorted(r.labels.items()):
                lines.append(f"  {k} = {v}")
            lines.append("")

        content = "\n".join(lines) + "\n"

        if self._target_file:
            try:
                Path(self._target_file).parent.mkdir(parents=True, exist_ok=True)
                Path(self._target_file).write_text(content)
                log.info("labels written", path=self._target_file)
            except Exception as e:
                log.error("labels write failed", error=str(e))
        else:
            sys.stdout.write(content)
