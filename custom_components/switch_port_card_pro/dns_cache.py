# Copyright (c) 2026 Kenneth Baker <bakerkj@umich.edu>
# SPDX-License-Identifier: MIT

"""Resolve hostnames without blocking the event loop, honouring the DNS TTL.

puresnmp's Client resolves a hostname with the blocking socket.gethostbyname()
every time one is constructed, which is every SNMP request, on Home Assistant's
event loop. Resolving here first and handing Client an IP address avoids that.

An address is reused until its DNS TTL expires, and concurrent requests share
one lookup. An expired address is never reused: if the refresh fails, the
request fails, so a switch that cannot be resolved shows as unavailable rather
than being polled at an address DNS no longer vouches for.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from ipaddress import ip_address

import aiodns
from aiodns.error import DNSError

_LOGGER = logging.getLogger(__name__)

# The system resolver (used for names DNS does not serve, such as /etc/hosts or
# mDNS) reports no TTL, so its answers are kept this long.
FALLBACK_TTL_S = 60

_cache: dict[str, tuple[str, float]] = {}  # host -> (address, monotonic expiry)
_inflight: dict[str, asyncio.Task[str | None]] = {}
_failing: set[str] = set()  # hosts whose last lookup failed (warn once)
_resolver: aiodns.DNSResolver | None = None
_resolver_loop: asyncio.AbstractEventLoop | None = None


def _get_resolver() -> aiodns.DNSResolver:
    """Return a resolver bound to the running loop."""
    global _resolver, _resolver_loop
    loop = asyncio.get_running_loop()
    if _resolver is None or _resolver_loop is not loop:
        _resolver = aiodns.DNSResolver(loop=loop)
        _resolver_loop = loop
    return _resolver


async def async_resolve_host(host: str) -> str | None:
    """Return an IPv4 address for host, or None if it cannot be resolved.

    IP address literals are returned unchanged.
    """
    try:
        ip_address(host)
    except ValueError:
        pass
    else:
        return host

    cached = _cache.get(host)
    if cached is not None and time.monotonic() < cached[1]:
        return cached[0]

    task = _inflight.get(host)
    if task is None:
        task = asyncio.ensure_future(_lookup(host))
        _inflight[host] = task

        def _forget(done: asyncio.Task[str | None], h: str = host) -> None:
            if _inflight.get(h) is done:
                del _inflight[h]

        task.add_done_callback(_forget)
    # Shield so one cancelled caller does not cancel the lookup others share.
    return await asyncio.shield(task)


def _store(host: str, address: str, ttl: float, source: str) -> str:
    _cache[host] = (address, time.monotonic() + ttl)
    if host in _failing:
        _failing.discard(host)
        _LOGGER.info("%s resolves again (%s, via %s)", host, address, source)
    return address


async def _lookup(host: str) -> str | None:
    """Look host up via DNS (with its TTL), falling back to the system resolver."""
    reason = ""
    try:
        result = await _get_resolver().query_dns(host, "A")
    except DNSError as err:
        reason = f"DNS: {err.args[-1] if err.args else err}"
    else:
        addresses = [
            addr for rec in result.answer if (addr := getattr(rec.data, "addr", None))
        ]
        if addresses:
            # The answer can be a CNAME chain; the shortest TTL in it governs.
            ttl = min(rec.ttl for rec in result.answer)
            return _store(host, addresses[0], ttl, "DNS")
        reason = "DNS: no A record"

    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, None, family=socket.AF_INET, type=socket.SOCK_DGRAM
        )
    except OSError as err:
        reason = f"{reason}; system resolver: {err}"
    else:
        if infos:
            return _store(host, str(infos[0][4][0]), FALLBACK_TTL_S, "system resolver")
        reason = f"{reason}; system resolver: no address"

    if host not in _failing:
        _failing.add(host)
        _LOGGER.warning(
            "Cannot resolve %s (%s); SNMP requests to it fail until it resolves",
            host,
            reason,
        )
    else:
        _LOGGER.debug("Still cannot resolve %s (%s)", host, reason)
    return None
