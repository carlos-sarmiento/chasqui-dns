"""Config file watcher — hot-reloads static_records on file change."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import yaml
from watchdog.events import FileModifiedEvent, FileSystemEventHandler
from watchdog.observers import Observer

from ..config import SidecarConfig
from ..log import get_logger

log = get_logger("config_watcher")


class _Handler(FileSystemEventHandler):
    def __init__(self, path: str, callback: Callable[[], None]) -> None:
        self._path = Path(path).name
        self._callback = callback

    def on_modified(self, event: FileModifiedEvent) -> None:  # type: ignore[override]
        if not event.is_directory and Path(event.src_path).name == self._path:
            self._callback()


class ConfigWatcher:
    def __init__(
        self,
        on_change: Callable[[SidecarConfig], Coroutine[Any, Any, None]],
    ) -> None:
        self._on_change = on_change
        self._observer: Observer | None = None

    async def watch(self, config_path: str, current_config: SidecarConfig) -> None:
        """Watch config file for changes and reload.

        On reload failure, logs the error and keeps the old config.
        Does NOT call load_config() which sys.exit()s on error — instead
        does its own safe YAML parse + Pydantic validation.
        """
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()

        def _notify() -> None:
            loop.call_soon_threadsafe(changed.set)

        p = Path(config_path)
        handler = _Handler(config_path, _notify)
        self._observer = Observer()
        self._observer.schedule(handler, str(p.parent), recursive=False)
        self._observer.start()
        log.info("watching config file", path=config_path)

        try:
            while True:
                await changed.wait()
                changed.clear()
                # Debounce — wait a bit for writes to settle
                await asyncio.sleep(0.5)
                try:
                    raw = yaml.safe_load(p.read_text()) or {}
                    new_config = SidecarConfig(**raw)
                    await self._on_change(new_config)
                    log.info("config reloaded successfully")
                except Exception as e:
                    log.error("config reload failed, keeping old config", error=str(e))
        finally:
            if self._observer:
                self._observer.stop()
                self._observer.join(timeout=2)
