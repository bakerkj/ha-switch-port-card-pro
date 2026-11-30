# Copyright (c) 2026 Kenneth Baker <bakerkj@umich.edu>
# SPDX-License-Identifier: MIT

"""A poll where the switch answers nothing fails, so entities go unavailable.

The SNMP helpers swallow network errors (and an unresolvable host) and return
empty results. Without this rule the poll "succeeded" with every port off, or
the fast path re-published the previous snapshot as if it were current.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.switch_port_card_pro.const import CONF_OID_IFHCINOCTETS
from custom_components.switch_port_card_pro.sensor import (
    SwitchPortCoordinator,
    SwitchPortData,
)

_SENSOR = "custom_components.switch_port_card_pro.sensor"


def _coordinator(hass: HomeAssistant, **kwargs: Any) -> SwitchPortCoordinator:
    coord = SwitchPortCoordinator(
        hass, "host", "public", 161, [1], {}, {}, "2c", False, 30, **kwargs
    )
    coord.manufacturer = "Cisco"
    return coord


async def test_full_poll_fails_when_nothing_answers(hass: HomeAssistant) -> None:
    with (
        patch(f"{_SENSOR}.async_snmp_walk", AsyncMock(return_value={})),
        patch(f"{_SENSOR}.async_snmp_get", AsyncMock(return_value=None)),
        patch(f"{_SENSOR}.async_snmp_bulk", AsyncMock(return_value={})),
        pytest.raises(UpdateFailed, match="No SNMP data from host"),
    ):
        await _coordinator(hass)._async_update_data()


async def test_full_poll_succeeds_on_a_partial_answer(hass: HomeAssistant) -> None:
    async def _walk(hass: Any, host: str, c: str, p: int, oid: str, **kw: Any) -> Any:
        if oid == CONF_OID_IFHCINOCTETS:
            return {f"{CONF_OID_IFHCINOCTETS}.1": "1000"}
        return {}

    with (
        patch(f"{_SENSOR}.async_snmp_walk", side_effect=_walk),
        patch(f"{_SENSOR}.async_snmp_get", AsyncMock(return_value=None)),
        patch(f"{_SENSOR}.async_snmp_bulk", AsyncMock(return_value={})),
    ):
        data = await _coordinator(hass)._full_update()

    assert "1" in data.ports  # a partial answer is still an update


async def test_fast_poll_fails_instead_of_republishing(hass: HomeAssistant) -> None:
    coord = _coordinator(hass, priority_ports=[1])
    coord.data = SwitchPortData(
        ports={"1": {"rx": 5, "tx": 5}}, bandwidth_mbps=0.0, system={}
    )

    async def _bulk(
        hass: Any, host: str, c: str, p: int, oids: list[str], **kw: Any
    ) -> dict[str, str | None]:
        return dict.fromkeys(oids)

    with (
        patch(f"{_SENSOR}.async_snmp_bulk", side_effect=_bulk),
        pytest.raises(UpdateFailed, match="No SNMP data from host"),
    ):
        await coord._fast_update()
