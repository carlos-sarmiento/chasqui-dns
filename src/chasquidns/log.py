"""Structured logging setup with optional OpenObserve HTTP sink."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

import httpx
import structlog


_openobserve_sink: OpenObserveSink | None = None

# Map string level names to stdlib logging levels
_LOG_LEVELS: dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}


class OpenObserveSink:
    """Batches JSON log records and ships them to OpenObserve."""

    def __init__(
        self,
        url: str,
        stream: str,
        username: str,
        password: str,
        instance_host: str = "",
        batch_size: int = 50,
        flush_interval: float = 5.0,
    ) -> None:
        self.endpoint = f"{url.rstrip('/')}/api/default/{stream}/_json"
        self.auth = (username, password)
        self.instance_host = instance_host
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self._buffer: list[dict[str, Any]] = []
        self._last_flush = time.monotonic()
        self._client = httpx.AsyncClient(timeout=10)
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(self.flush_interval)
            await self.flush()

    async def flush(self) -> None:
        if not self._buffer:
            return
        batch = self._buffer[:]
        self._buffer.clear()
        try:
            await self._client.post(
                self.endpoint,
                json=batch,
                auth=self.auth,
            )
        except Exception:
            pass  # don't crash on log shipping failure

    def enqueue(self, record: dict[str, Any]) -> None:
        record["_instance_host"] = self.instance_host
        self._buffer.append(record)

    async def shutdown(self) -> None:
        if self._task:
            self._task.cancel()
        await self.flush()
        await self._client.aclose()


def _openobserve_processor(
    logger: Any, method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """structlog processor that sends a copy to OpenObserve."""
    if _openobserve_sink is not None:
        record = {
            "_timestamp": datetime.now(timezone.utc).isoformat(),
            "level": method_name,
            **{k: str(v) if not isinstance(v, (str, int, float, bool, type(None))) else v for k, v in event_dict.items()},
        }
        _openobserve_sink.enqueue(record)
    return event_dict


def setup_logging(level: str = "info", openobserve_config: dict[str, Any] | None = None) -> None:
    """Configure structlog with console + optional OpenObserve output."""
    global _openobserve_sink

    processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="iso"),
        _openobserve_processor,
        structlog.dev.ConsoleRenderer(),
    ]

    log_level = _LOG_LEVELS.get(level.lower(), logging.INFO)

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )

    if openobserve_config and openobserve_config.get("url"):
        _openobserve_sink = OpenObserveSink(
            url=openobserve_config["url"],
            stream=openobserve_config.get("stream", "chasqui_dns"),
            username=openobserve_config.get("username", ""),
            password=openobserve_config.get("password", ""),
            instance_host=openobserve_config.get("instance_host", ""),
        )


async def start_log_shipping() -> None:
    if _openobserve_sink:
        await _openobserve_sink.start()


async def shutdown_log_shipping() -> None:
    if _openobserve_sink:
        await _openobserve_sink.shutdown()


def get_logger(name: str = "") -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(component=name) if name else structlog.get_logger()
