"""CNAME target validation — verifies targets resolve before accepting records."""

from __future__ import annotations

import asyncio
import time

from ..log import get_logger
from ..models import DnsRecord, RecordType

log = get_logger("server.cname_validator")

# Cache: target_domain → timestamp of positive resolution
_cache: dict[str, float] = {}
_CACHE_TTL = 300  # 5 minutes


async def resolve_target(target: str) -> bool:
    """Check if a CNAME target resolves to an A or AAAA record.

    Only positive results are cached (5 minutes). Negative results
    are never cached — each check re-resolves to detect recovery quickly.
    """
    target = target.rstrip(".")

    # Check positive cache
    if target in _cache:
        if time.monotonic() - _cache[target] < _CACHE_TTL:
            return True
        else:
            del _cache[target]

    loop = asyncio.get_running_loop()
    try:
        await loop.getaddrinfo(target, None)
        _cache[target] = time.monotonic()
        return True
    except OSError:
        return False


async def validate_records(
    incoming: list[DnsRecord],
    existing: dict[str, DnsRecord],
) -> list[DnsRecord]:
    """Validate CNAME records — only accept those with resolvable targets.

    For CNAMEs that fail resolution:
    - If the domain already exists in the store, refresh it (keep serving)
    - If it doesn't exist yet, drop it (don't register a broken CNAME)

    A records pass through unchanged.
    """
    validated: list[DnsRecord] = []

    for record in incoming:
        if record.record_type != RecordType.CNAME:
            validated.append(record)
            continue

        if await resolve_target(record.target):
            validated.append(record)
        else:
            if record.domain in existing:
                # Domain already registered — refresh it so it doesn't expire
                log.warning(
                    "CNAME target unresolvable — refreshing existing record",
                    domain=record.domain,
                    target=record.target,
                )
                validated.append(existing[record.domain])
            else:
                log.error(
                    "CNAME target unresolvable — rejecting new record",
                    domain=record.domain,
                    target=record.target,
                )

    return validated
