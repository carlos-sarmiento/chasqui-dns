#!/usr/bin/env python3
"""Polls A record for git.corp.example ~1000 times/sec for 10 seconds, logs failure rate."""

import asyncio
import dns.asyncresolver
import time

HOST = "git.corp.example"
SERVER = "10.0.50.1"
RATE = 1000
DURATION = 10

success = 0
fail = 0


async def query(resolver):
    global success, fail
    try:
        answer = await asyncio.wait_for(
            resolver.resolve(HOST, "A"), timeout=2
        )
        if answer:
            success += 1
        else:
            fail += 1
    except Exception:
        fail += 1


async def main():
    resolver = dns.asyncresolver.Resolver()
    resolver.nameservers = [SERVER]

    total = RATE * DURATION
    interval = 1.0 / RATE

    print(f"Polling {HOST} @ {SERVER}: ~{RATE} req/s for {DURATION}s ({total} total)")
    print(f"Started at {time.strftime('%Y-%m-%dT%H:%M:%S')}")

    start = time.monotonic()
    tasks = []

    for i in range(total):
        tasks.append(asyncio.create_task(query(resolver)))

        # Pace to maintain target rate
        expected = (i + 1) * interval
        elapsed = time.monotonic() - start
        sleep_time = expected - elapsed
        if sleep_time > 0:
            await asyncio.sleep(sleep_time)

    await asyncio.gather(*tasks)

    wall = time.monotonic() - start
    total_done = success + fail
    fail_pct = (fail / total_done * 100) if total_done else 0
    actual_rate = total_done / wall if wall else 0

    print()
    print("=== Results ===")
    print(f"Total queries:  {total_done}")
    print(f"Success:        {success}")
    print(f"Failed:         {fail}")
    print(f"Failure rate:   {fail_pct:.2f}%")
    print(f"Wall time:      {wall:.2f}s")
    print(f"Actual rate:    {actual_rate:.0f} req/s")


if __name__ == "__main__":
    asyncio.run(main())
