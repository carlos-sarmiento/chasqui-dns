#!/usr/bin/env python3
"""Stress-test DNS resolution for a domain to reproduce intermittent failures."""

import argparse
import asyncio
import dns.asyncresolver
import time
import sys


async def resolve_once(resolver, domain, qtype, idx):
    try:
        t0 = time.monotonic()
        answer = await resolver.resolve(domain, qtype)
        elapsed = (time.monotonic() - t0) * 1000
        records = [r.to_text() for r in answer]
        return idx, "OK", elapsed, records
    except Exception as e:
        elapsed = (time.monotonic() - t0) * 1000
        return idx, "FAIL", elapsed, str(e)


async def run(domain, qtype, server, port, count, concurrency):
    resolver = dns.asyncresolver.Resolver()
    if server:
        resolver.nameservers = [server]
    if port:
        resolver.port = port

    print(f"Target: {domain} ({qtype}) via {server or 'system resolver'}:{port or 53}")
    print(f"Queries: {count}, concurrency: {concurrency}\n")

    sem = asyncio.Semaphore(concurrency)
    ok = 0
    fail = 0
    failures = []

    async def limited(i):
        async with sem:
            return await resolve_once(resolver, domain, qtype, i)

    t_start = time.monotonic()
    tasks = [asyncio.create_task(limited(i)) for i in range(count)]

    for coro in asyncio.as_completed(tasks):
        idx, status, elapsed, detail = await coro
        if status == "OK":
            ok += 1
            print(f"  [{idx:4d}] OK  {elapsed:6.1f}ms  {detail}")
        else:
            fail += 1
            failures.append((idx, detail))
            print(f"  [{idx:4d}] FAIL {elapsed:6.1f}ms  {detail}", file=sys.stderr)

    total = time.monotonic() - t_start
    print(f"\n--- Results ---")
    print(f"Total: {count}  OK: {ok}  FAIL: {fail}  Time: {total:.2f}s")
    if failures:
        print(f"\nFailures:")
        for idx, detail in failures:
            print(f"  [{idx}] {detail}")
        sys.exit(1)


def main():
    p = argparse.ArgumentParser(description="DNS resolution stress test")
    p.add_argument("domain", nargs="?", default="app.corp.example")
    p.add_argument("-t", "--type", default="A", help="query type (default: A)")
    p.add_argument("-s", "--server", default=None, help="DNS server IP (default: system)")
    p.add_argument("-p", "--port", type=int, default=None, help="DNS port (default: 53)")
    p.add_argument("-n", "--count", type=int, default=100, help="number of queries (default: 100)")
    p.add_argument("-c", "--concurrency", type=int, default=20, help="max concurrent queries (default: 20)")
    main_args = p.parse_args()
    asyncio.run(run(main_args.domain, main_args.type, main_args.server, main_args.port, main_args.count, main_args.concurrency))


if __name__ == "__main__":
    main()
