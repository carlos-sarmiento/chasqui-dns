"""Plugin registry — discovers and manages plugins from config."""

from __future__ import annotations

from ..config import PluginsConfig
from ..log import get_logger
from ..models import DnsRecord
from .base import ChasquiPlugin
from .dnsserver import DnsServerPlugin
from .print_labels import PrintLabelsPlugin
from .zone_file import ZoneFilePlugin

log = get_logger("plugins.registry")

PLUGIN_MAP: dict[str, type[ChasquiPlugin]] = {
    "dnsserver": DnsServerPlugin,
    "dns_zone_file": ZoneFilePlugin,
    "print_all_labels": PrintLabelsPlugin,
}


class PluginRegistry:
    def __init__(self) -> None:
        self._plugins: list[ChasquiPlugin] = []

    async def configure_from_config(self, plugins_config: PluginsConfig) -> None:
        """Instantiate and configure plugins based on config."""
        for plugin_name, plugin_cls in PLUGIN_MAP.items():
            cfg = getattr(plugins_config, plugin_name, None)
            if cfg is not None:
                plugin = plugin_cls()
                await plugin.configure(cfg.model_dump())
                self._plugins.append(plugin)
                log.info("plugin loaded", plugin=plugin.name)

    async def process_records(self, records: list[DnsRecord]) -> None:
        """Push records to all active plugins."""
        for plugin in self._plugins:
            try:
                await plugin.process_records(records)
            except Exception as e:
                log.error("plugin error", plugin=plugin.name, error=str(e))

    async def shutdown(self) -> None:
        for plugin in self._plugins:
            try:
                await plugin.shutdown()
            except Exception as e:
                log.error("plugin shutdown error", plugin=plugin.name, error=str(e))
