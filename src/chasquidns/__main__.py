"""ChasquiDNS entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from .config import ServerConfig, SidecarConfig, load_config
from .log import get_logger, setup_logging


async def run_server(config: ServerConfig) -> None:
    from .server.app import create_app, start_server

    log = get_logger("server")
    log.info("starting ChasquiDNS server", port=config.listen.api_port)

    app = create_app(config)
    await start_server(app, config)


async def run_sidecar(config: SidecarConfig) -> None:
    from .sidecar.runner import SidecarRunner

    log = get_logger("sidecar")
    log.info("starting ChasquiDNS sidecar", host_id=config.host_id)

    runner = SidecarRunner(config)
    await runner.run()


async def async_main(config: ServerConfig | SidecarConfig) -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    try:
        if isinstance(config, ServerConfig):
            task = asyncio.create_task(run_server(config))
        else:
            task = asyncio.create_task(run_sidecar(config))

        await stop_event.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    finally:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="ChasquiDNS — DNS sync for Docker")
    parser.add_argument("-c", "--config", help="Path to config file")
    args = parser.parse_args()

    config = load_config(args.config)
    setup_logging(level=config.log_level)

    log = get_logger("main")
    log.info("ChasquiDNS starting", mode=config.mode)

    try:
        asyncio.run(async_main(config))
    except KeyboardInterrupt:
        log.info("shutting down")


if __name__ == "__main__":
    main()
