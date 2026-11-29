# Copyright (c) 2026 Kenneth Baker <bakerkj@umich.edu>
# SPDX-License-Identifier: MIT

"""Tests for the TTL-honouring, non-blocking hostname cache."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiodns.error import DNSError
from homeassistant.core import HomeAssistant

from custom_components.switch_port_card_pro import dns_cache, snmp_helper

_HOST = "switch.example"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _answer(addr: str, a_ttl: int, cname_ttl: int | None = None) -> Any:
    records = []
    if cname_ttl is not None:
        records.append(SimpleNamespace(ttl=cname_ttl, data=SimpleNamespace(cname="x")))
    records.append(SimpleNamespace(ttl=a_ttl, data=SimpleNamespace(addr=addr)))
    return SimpleNamespace(answer=records)


@pytest.fixture
def clock() -> Generator[Clock]:
    c = Clock()
    with patch(f"{dns_cache.__name__}.time.monotonic", c):
        yield c


@pytest.fixture
def query() -> Generator[AsyncMock]:
    """Reset the cache and stand in for the DNS resolver."""
    dns_cache._cache.clear()
    dns_cache._inflight.clear()
    dns_cache._failing.clear()
    q = AsyncMock()
    with patch.object(
        dns_cache, "_get_resolver", return_value=SimpleNamespace(query_dns=q)
    ):
        yield q


async def test_ip_literal_is_not_looked_up(query: AsyncMock) -> None:
    assert await dns_cache.async_resolve_host("192.0.2.7") == "192.0.2.7"
    query.assert_not_awaited()


async def test_address_reused_until_the_shortest_ttl_in_the_chain_expires(
    query: AsyncMock, clock: Clock
) -> None:
    """A CNAME (1800 s) to an A record (300 s) is cached for 300 s."""
    query.return_value = _answer("192.0.2.10", a_ttl=300, cname_ttl=1800)
    assert await dns_cache.async_resolve_host(_HOST) == "192.0.2.10"

    clock.now += 299
    assert await dns_cache.async_resolve_host(_HOST) == "192.0.2.10"
    assert query.await_count == 1

    clock.now += 2
    query.return_value = _answer("192.0.2.11", a_ttl=300)
    assert await dns_cache.async_resolve_host(_HOST) == "192.0.2.11"
    assert query.await_count == 2


async def test_expired_address_is_not_reused_when_refresh_fails(
    query: AsyncMock, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """After expiry a failed lookup yields None, warns once, and recovers."""
    query.return_value = _answer("192.0.2.10", a_ttl=60)
    assert await dns_cache.async_resolve_host(_HOST) == "192.0.2.10"

    clock.now += 61
    query.side_effect = DNSError(12, "Timeout while contacting DNS servers")
    with (
        patch.object(
            asyncio.get_running_loop(),
            "getaddrinfo",
            AsyncMock(side_effect=socket.gaierror("Name does not resolve")),
        ),
        caplog.at_level(logging.DEBUG, logger=dns_cache.__name__),
    ):
        assert await dns_cache.async_resolve_host(_HOST) is None
        assert await dns_cache.async_resolve_host(_HOST) is None

    warnings = [
        r
        for r in caplog.records
        if r.name == dns_cache.__name__ and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert _HOST in warnings[0].getMessage()

    query.side_effect = None
    query.return_value = _answer("192.0.2.10", a_ttl=60)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=dns_cache.__name__):
        assert await dns_cache.async_resolve_host(_HOST) == "192.0.2.10"
    assert any("resolves again" in r.getMessage() for r in caplog.records)


async def test_concurrent_callers_share_one_lookup(query: AsyncMock) -> None:
    gate = asyncio.Event()

    async def _slow(*_: Any) -> Any:
        await gate.wait()
        return _answer("192.0.2.10", a_ttl=300)

    query.side_effect = _slow
    callers = [
        asyncio.ensure_future(dns_cache.async_resolve_host(_HOST)) for _ in range(20)
    ]
    await asyncio.sleep(0)
    gate.set()

    assert await asyncio.gather(*callers) == ["192.0.2.10"] * 20
    assert query.await_count == 1


async def test_name_dns_does_not_serve_uses_system_resolver(
    query: AsyncMock, clock: Clock
) -> None:
    """NXDOMAIN falls back to getaddrinfo (e.g. /etc/hosts), cached 60 s."""
    query.side_effect = DNSError(4, "Domain name not found")
    gai = AsyncMock(return_value=[(2, 2, 17, "", ("192.0.2.20", 0))])
    with patch.object(asyncio.get_running_loop(), "getaddrinfo", gai):
        assert await dns_cache.async_resolve_host(_HOST) == "192.0.2.20"
        clock.now += dns_cache.FALLBACK_TTL_S - 1
        assert await dns_cache.async_resolve_host(_HOST) == "192.0.2.20"
        assert gai.await_count == 1
        clock.now += 2
        assert await dns_cache.async_resolve_host(_HOST) == "192.0.2.20"
        assert gai.await_count == 2


async def test_unresolvable_host_fails_the_request_without_a_client(
    hass: HomeAssistant,
) -> None:
    """The SNMP helpers fail fast when the host cannot be resolved."""
    with (
        patch.object(snmp_helper, "async_resolve_host", AsyncMock(return_value=None)),
        patch.object(snmp_helper, "Client", side_effect=AssertionError("no client")),
    ):
        assert (
            await snmp_helper.async_snmp_get(hass, _HOST, "public", 161, "1.3.6.1")
            is None
        )
        assert (
            await snmp_helper.async_snmp_walk(hass, _HOST, "public", 161, "1.3.6.1")
            == {}
        )
