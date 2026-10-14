"""ChasquiDNS entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal

from .config import ServerConfig, SidecarConfig, load_config
from .log import get_logger, setup_logging


async def run_server(config: ServerConfig) -> None:
    from .server.app import create_app, start_server

    log = get_logger("server")
    log.info("starting ChasquiDNS server", port=config.listen.api_port)

    app = create_app(config)
    await start_server(app, config)


async def async_main(config: ServerConfig | SidecarConfig) -> None:
    exit_code = 0
    if isinstance(config, ServerConfig):
        # Uvicorn handles its own signal handling — run directly
        await run_server(config)
    else:
        # Sidecar needs our own signal handling for graceful shutdown
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop_event.set)

        from .sidecar.runner import SidecarRunner

        log = get_logger("sidecar")
        log.info("starting ChasquiDNS sidecar", host_id=config.host_id)

        runner = SidecarRunner(config)
        runner_task = asyncio.create_task(runner.run())
        stop_task = asyncio.create_task(stop_event.wait())
        await asyncio.wait({runner_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if runner_task.done():
            # The runner stopped on its own after a failure; exit non-zero so
            # the container restart policy brings the sidecar back.
            exit_code = runner_task.result()
        else:
            runner.stop()
            await asyncio.wait({runner_task}, timeout=5)
        stop_task.cancel()

    get_logger("main").info("shutting down", exit_code=exit_code)
    os._exit(exit_code)


def main() -> None:
    parser = argparse.ArgumentParser(description="ChasquiDNS — DNS sync for Docker")
    parser.add_argument("-c", "--config", help="Path to config file")
    args = parser.parse_args()

    config = load_config(args.config)
    setup_logging(level=config.log_level)

    log = get_logger("main")
    log.info("ChasquiDNS starting", mode=config.mode)

    # Prevent SIGINT from raising KeyboardInterrupt — we handle
    # shutdown via the asyncio signal handler in async_main.
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    try:
        asyncio.run(async_main(config))
    except SystemExit:
        pass


if __name__ == "__main__":
    main()
