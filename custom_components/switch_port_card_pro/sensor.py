# Copyright (c) 2025 partach (original switch_port_card_pro)
# Copyright (c) 2026 Kenneth Baker <bakerkj@umich.edu> (modifications)
# SPDX-License-Identifier: MIT

"""Async sensor platform for Switch Port Card Pro."""

from __future__ import annotations

import asyncio
import logging
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    UnitOfDataRate,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry
from homeassistant.helpers.device_registry import (
    DeviceInfo,
    EventDeviceRegistryUpdatedData,
)
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_device_registry_updated_event
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util
from puresnmp.exc import SnmpError

from .const import (
    CONF_DEFAULT_ENABLED_SENSORS,
    CONF_OID_ENT_PHYSICAL_NAME,
    CONF_OID_ENT_SENSOR_OPSTATUS,
    CONF_OID_ENT_SENSOR_TYPE,
    CONF_OID_ENT_SENSOR_VALUE,
    CONF_OID_IFADMINSTATUS,
    CONF_OID_IFHCINOCTETS,
    CONF_OID_IFHCOUTOCTETS,
    CONF_OID_IFHIGHSPEED,
    CONF_OID_IFINDISCARDS,
    CONF_OID_IFINERRORS,
    CONF_OID_IFLASTCHANGE,
    CONF_OID_IFOUTDISCARDS,
    CONF_OID_IFOUTERRORS,
    CONF_OID_POE_BUDGET_TOTAL,
    CONF_OID_SYSUPTIME,
    DEFAULT_MAX_CLIENTS_TO_LINK,
    DOMAIN,
    HP_MANUFACTURER_KEYWORDS,
    HP_OID_CPU_REALTIME,
    HP_OID_FIRMWARE,
    HP_OID_MEMORY_TOTAL,
    HP_OID_MEMORY_USED,
    HP_OID_POE_CLASS,
    HP_OID_POE_POWER,
    HP_OID_POE_POWER_LEGACY,
    HP_OID_POE_STATUS,
    OID_LLDP_LOC_CHASSIS_ID,
    OID_LLDP_REM_CHASSIS_ID,
    SNMP_VERSION_TO_MP_MODEL,
)
from .snmp_helper import (
    async_snmp_bulk,
    async_snmp_get,
    async_snmp_walk,
)

if TYPE_CHECKING:
    from .entity_manager import PortEntityManager

_LOGGER = logging.getLogger(__name__)

# Tolerance for boot-time drift before we treat sysUpTime as a real reboot
# (vs. poll/network/clock jitter). Anything inside this window keeps the
# previously cached boot datetime so the sensor doesn't churn every poll.
BOOT_TIME_JITTER_S = 5.0


def _chassis_id_to_mac(value: str) -> str | None:
    """An LLDP chassis-id as ``aa:bb:cc:dd:ee:ff``, or None if it isn't a MAC.

    async_snmp_walk renders a binary OctetString as ``0x<hex>`` (see
    _value_to_str). lldpChassisIdSubtype = macAddress(4) is six octets, so a
    ``0x`` value with 12 hex digits is the neighbour's MAC; any other
    chassis-id subtype (a system name, a network address, an interface name)
    is not a linkable MAC and is skipped. A MAC whose six octets happen to all
    be printable ASCII would decode to text instead of ``0x`` and be missed --
    vanishingly unlikely for real AP/switch OUIs, and only a missed link, not a
    wrong one.
    """
    if value.startswith("0x"):
        hexpart = value[2:]
        if len(hexpart) == 12:
            try:
                int(hexpart, 16)
            except ValueError:
                return None
            return ":".join(hexpart[i : i + 2] for i in range(0, 12, 2))
    return None


def _select_port_link_macs(neighbor_macs: set[str], fdb_macs: set[str]) -> list[str]:
    """A port's link MACs: the LLDP neighbour outright, else the FDB clients.

    LLDP wins whenever a neighbour is present -- so an AP-uplink port links to
    the AP alone and never to the wifi clients the FDB also sees on it, even
    when the AP momentarily reports a single client. The FDB set is used only
    when there is no neighbour. Sorted for a stable, comparable result.
    """
    return sorted(neighbor_macs or fdb_macs)


@dataclass
class SwitchPortData:
    ports: dict[str, dict[str, Any]]
    bandwidth_mbps: float
    system: dict[str, Any]


# Entities written per event-loop tick when spreading a poll's state updates.
# Writing a switch's worth of entities in one tick briefly blocks the loop;
# small chunks with a yield between keep any single tick short.
_LISTENER_FLUSH_CHUNK = 20


class SwitchPortCoordinator(DataUpdateCoordinator[SwitchPortData]):
    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        community: str,
        snmp_port: int,
        ports: list[int],
        base_oids: dict[str, str],
        system_oids: dict[str, str],
        snmp_version: str,
        include_vlans: bool,
        update_seconds: int,
        fast_update_seconds: int | None = None,
        priority_ports: list[int] | None = None,
        record_decimation: int = 1,
    ) -> None:
        fast_seconds = fast_update_seconds or update_seconds
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{host}",
            update_interval=timedelta(seconds=fast_seconds),
        )
        self.host = host
        self.community = community
        self.snmp_port = snmp_port
        self.ports = ports
        self.base_oids = base_oids
        self.system_oids = system_oids
        self.include_vlans = include_vlans
        self.mp_model = SNMP_VERSION_TO_MP_MODEL.get(snmp_version, 1)
        self.port_mapping: dict[int, dict[str, Any]] = {}
        self.update_seconds = update_seconds
        self.fast_update_seconds = fast_seconds
        self.priority_ports = [p for p in (priority_ports or []) if p in ports]
        # Populated by async_setup_entry after construction.
        self.device_name: str | None = None
        self.manufacturer: str = "Unknown"
        self.enable_port_mac_link: bool = True
        self.enable_port_lldp_link: bool = True
        self.max_clients_to_link: int = DEFAULT_MAX_CLIENTS_TO_LINK
        self.entity_manager: PortEntityManager | None = None
        # How many fast ticks make up one slow tick. 1 means feature is effectively off.
        self._slow_every = (
            max(1, round(update_seconds / fast_seconds))
            if fast_seconds and fast_seconds < update_seconds
            else 1
        )
        self._tick = 0
        # if_index → (rx_bytes, tx_bytes, monotonic_time) — used to compute live per-port rates centrally
        self._prev_port_counters: dict[int, tuple[int, int, float]] = {}
        # if_index → raw ifLastChange ticks last seen, and the absolute
        # datetime it resolved to. The timestamp is only recomputed when the
        # raw value changes (a real port transition), so it stays stable
        # between transitions instead of jittering every poll.
        self._last_change_ticks: dict[int, int] = {}
        self._last_change_dt: dict[int, Any] = {}
        # Switch boot time, derived from sysUpTime. Recomputed only when the
        # candidate drifts > BOOT_TIME_JITTER_S (poll/clock noise) — otherwise
        # the timestamp would change every poll and spam the recorder.
        self._boot_dt: Any | None = None
        self._last_uptime_ticks: int | None = None
        # Recorder decimation. SNMP still polls every full update; rx/tx
        # rates and PoE power only refresh their published value once per
        # `record_decimation` full polls. Different ports are phase-staggered
        # by a CRC32 of their key so emissions spread across the window
        # instead of all firing on cycle 0. Priority ports bypass this and
        # always emit (they're the user's explicit "I want this fast" path).
        self._record_decimation = max(1, int(record_decimation))
        self._poll_cycle: int = -1
        # if_index → last published (rx_bps, tx_bps), held between emit cycles.
        self._port_rate_out: dict[int, tuple[int, int]] = {}
        # if_index → last published PoE power in mW (held between emit cycles).
        self._port_poe_out: dict[int, int] = {}
        # Aggregate bandwidth (Mbps): reference (bytes, monotonic_time) advances
        # only on emit; held value re-published between emits.
        self._bandwidth_ref: tuple[int, float] | None = None
        self._held_bandwidth_mbps: float = 0.0
        # In-flight task that spreads a poll's entity writes across ticks; a
        # newer poll supersedes it.
        self._flush_task: asyncio.Task[None] | None = None

    def _emit_now(self, key: str) -> bool:
        """Whether ``key``'s decimated value should refresh on this poll.

        Phase-staggered by a stable hash of the key so distinct keys land
        on different cycles, spreading recorder writes evenly across the
        decimation window instead of bursting them all together.
        """
        span = self._record_decimation
        if span <= 1:
            return True
        return self._poll_cycle % span == zlib.crc32(key.encode()) % span

    @callback
    def async_update_listeners(self) -> None:
        """Notify listeners, spread across ticks when there are many.

        The base method calls every listener in one tick; a switch's worth of
        entities then flush at once and briefly stall the loop. Above one chunk
        we write them in batches with a yield between, so no single tick does
        the whole burst. Deferred writes still read the latest ``self.data``, so
        values are as fresh as before — only the write timing is spread out.
        """
        if len(self._listeners) <= _LISTENER_FLUSH_CHUNK:
            for update_callback, _ in list(self._listeners.values()):
                update_callback()
            return
        # A newer poll supersedes an in-flight flush: its writes read the same
        # latest data, so cancel the old batch rather than double-writing.
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
        # Snapshot the listener keys (remove-listener handles), not the callbacks:
        # the flush re-checks each against the live self._listeners per chunk, so a
        # listener that unsubscribes during a sleep(0) yield is skipped instead of
        # invoked after its entity was removed (which would raise and abort the rest).
        self._flush_task = self.hass.async_create_task(
            self._async_flush_listeners(list(self._listeners)),
            name=f"{DOMAIN}_flush_{self.host}",
        )

    async def _async_flush_listeners(self, keys: list[int]) -> None:
        """Call still-registered listeners in chunks, yielding between chunks."""
        for start in range(0, len(keys), _LISTENER_FLUSH_CHUNK):
            for key in keys[start : start + _LISTENER_FLUSH_CHUNK]:
                entry = self._listeners.get(key)
                if entry is not None:
                    entry[0]()  # the update_callback, only if still subscribed
            await asyncio.sleep(0)

    async def async_shutdown(self) -> None:
        """Cancel any in-flight listener flush, then shut down normally."""
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
        await super().async_shutdown()

    def _resolve_boot_time(self, sys_uptime_ticks: int | None) -> Any:
        """Stable datetime the switch came online.

        Recomputed only when sysUpTime resets (reboot) or the candidate
        boot moment drifts past BOOT_TIME_JITTER_S — otherwise small poll
        timing variations would push a new state every tick.
        """
        if sys_uptime_ticks is None:
            return self._boot_dt
        candidate = dt_util.utcnow() - timedelta(seconds=sys_uptime_ticks / 100.0)
        prev_ticks = self._last_uptime_ticks
        rebooted = prev_ticks is not None and sys_uptime_ticks < prev_ticks
        self._last_uptime_ticks = sys_uptime_ticks
        if self._boot_dt is None or rebooted:
            self._boot_dt = candidate
            return self._boot_dt
        drift = abs((candidate - self._boot_dt).total_seconds())
        if drift > BOOT_TIME_JITTER_S:
            self._boot_dt = candidate
        return self._boot_dt

    def _resolve_last_change(
        self,
        if_index: int,
        sys_uptime_ticks: int | None,
        last_change_map: dict[int, Any],
    ) -> Any:
        """Absolute datetime of the port's last state change (stable)."""
        ticks = last_change_map.get(if_index)
        if ticks is None or sys_uptime_ticks is None:
            return self._last_change_dt.get(if_index)
        if (
            self._last_change_ticks.get(if_index) != ticks
            or if_index not in self._last_change_dt
        ):
            seconds_ago = max(0.0, (sys_uptime_ticks - ticks) / 100.0)
            self._last_change_dt[if_index] = dt_util.utcnow() - timedelta(
                seconds=seconds_ago
            )
            self._last_change_ticks[if_index] = ticks
        return self._last_change_dt[if_index]

    async def _async_update_data(self) -> SwitchPortData:
        do_full = (
            self.data is None
            or not self.priority_ports
            or self._slow_every <= 1
            or (self._tick % self._slow_every) == 0
        )
        self._tick += 1
        if not do_full:
            try:
                return await self._fast_update()
            except SnmpError, OSError:
                _LOGGER.debug(
                    "Fast priority-port update failed on %s, falling back to full poll",
                    self.host,
                    exc_info=True,
                )
        return await self._full_update()

    async def _full_update(self) -> SwitchPortData:
        try:
            self._poll_cycle += 1
            if not self.port_mapping:
                # Fallback if detection somehow failed in __init__
                self.port_mapping = {
                    p: {
                        "if_index": p,
                        "name": f"Port {p}",
                        "is_sfp": False,
                        "is_copper": True,
                    }
                    for p in self.ports
                }
            # === PORT WALKS ===
            oids_to_walk = [
                "rx",
                "tx",
                "status",
                "speed",
                "name",
                "poe_power",
                "poe_status",
                "poe_class",
                "port_custom",
            ]
            if self.include_vlans and self.base_oids.get("vlan"):
                oids_to_walk.append("vlan")

            tasks = [
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    self.base_oids[k],
                    mp_model=self.mp_model,
                )
                for k in oids_to_walk
                if self.base_oids.get(k)
            ]
            # Always walk standard IF-MIB OIDs — not user-configurable
            (
                hc_rx_raw,
                hc_tx_raw,
                in_errors_raw,
                out_errors_raw,
                in_discards_raw,
                out_discards_raw,
                admin_status_raw,
                last_change_raw,
                high_speed_raw,
                *results,
            ) = await asyncio.gather(
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFHCINOCTETS,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFHCOUTOCTETS,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFINERRORS,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFOUTERRORS,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFINDISCARDS,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFOUTDISCARDS,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFADMINSTATUS,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFLASTCHANGE,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_IFHIGHSPEED,
                    mp_model=self.mp_model,
                ),
                *tasks,
                return_exceptions=True,
            )

            # The helpers swallow SNMP and network errors and return {}, so a
            # switch that is down or cannot be resolved produces an all-empty
            # port-table round rather than an exception. A live switch always
            # answers IF-MIB, so report that as a failed update: entities go
            # unavailable instead of showing every port off.
            if not any(
                raw and not isinstance(raw, BaseException)
                for raw in (
                    hc_rx_raw,
                    hc_tx_raw,
                    in_errors_raw,
                    out_errors_raw,
                    in_discards_raw,
                    out_discards_raw,
                    admin_status_raw,
                    last_change_raw,
                    high_speed_raw,
                    *results,
                )
            ):
                raise UpdateFailed(f"No SNMP data from {self.host}")

            walk_map: dict[str, dict[str, str]] = {}
            for key, result in zip(
                [k for k in oids_to_walk if self.base_oids.get(k)], results
            ):
                if isinstance(result, Exception):
                    _LOGGER.error("SNMP walk failed for %s: %s", key, result)
                    walk_map[key] = {}
                elif not result:
                    #     _LOGGER.warning("SNMP walk empty for %s → using defaults", key) # suppress unneeded log
                    walk_map[key] = {}
                else:
                    walk_map[key] = cast("dict[str, str]", result)

            # HP PoE auto-detection: fill in missing PoE walk results when OIDs are not manually configured.
            manufacturer = getattr(self, "manufacturer", "").lower()
            is_hp = any(m in manufacturer for m in HP_MANUFACTURER_KEYWORDS)
            is_unknown_manufacturer = not manufacturer or manufacturer == "unknown"
            if is_hp or is_unknown_manufacturer:
                hp_poe_keys: list[str] = []
                hp_poe_tasks = []
                for key, oid in (
                    ("poe_power", HP_OID_POE_POWER),
                    ("poe_status", HP_OID_POE_STATUS),
                    ("poe_class", HP_OID_POE_CLASS),
                ):
                    if not self.base_oids.get(key, "").strip():
                        hp_poe_keys.append(key)
                        hp_poe_tasks.append(
                            async_snmp_walk(
                                self.hass,
                                self.host,
                                self.community,
                                self.snmp_port,
                                oid,
                                mp_model=self.mp_model,
                            )
                        )
                if hp_poe_tasks:
                    hp_poe_results = await asyncio.gather(
                        *hp_poe_tasks, return_exceptions=True
                    )
                    for key, result in zip(hp_poe_keys, hp_poe_results):
                        walk_map[key] = (
                            cast("dict[str, str]", result)
                            if not isinstance(result, Exception) and result
                            else {}
                        )
                # Older HP switches (e.g. 2520) use column 3 for mW instead of column 8 — fall back if primary returned empty.
                if (
                    not walk_map.get("poe_power")
                    and not self.base_oids.get("poe_power", "").strip()
                ):
                    legacy = await async_snmp_walk(
                        self.hass,
                        self.host,
                        self.community,
                        self.snmp_port,
                        HP_OID_POE_POWER_LEGACY,
                        mp_model=self.mp_model,
                    )
                    if legacy:
                        walk_map["poe_power"] = legacy

            def parse(raw: dict[str, str], int_val: bool = True) -> dict[int, Any]:
                out = {}
                for oid, val in raw.items():
                    try:
                        idx = int(oid.split(".")[-1])
                        out[idx] = int(val) if int_val else val
                    except ValueError, IndexError:
                        continue
                return out

            rx = parse(walk_map.get("rx", {}))
            tx = parse(walk_map.get("tx", {}))
            hc_rx = parse(
                cast("dict[str, str]", hc_rx_raw)
                if not isinstance(hc_rx_raw, Exception)
                else {}
            )
            hc_tx = parse(
                cast("dict[str, str]", hc_tx_raw)
                if not isinstance(hc_tx_raw, Exception)
                else {}
            )
            in_errors = parse(
                cast("dict[str, str]", in_errors_raw)
                if not isinstance(in_errors_raw, Exception)
                else {}
            )
            out_errors = parse(
                cast("dict[str, str]", out_errors_raw)
                if not isinstance(out_errors_raw, Exception)
                else {}
            )
            in_discards = parse(
                cast("dict[str, str]", in_discards_raw)
                if not isinstance(in_discards_raw, Exception)
                else {}
            )
            out_discards = parse(
                cast("dict[str, str]", out_discards_raw)
                if not isinstance(out_discards_raw, Exception)
                else {}
            )
            admin_status = parse(
                cast("dict[str, str]", admin_status_raw)
                if not isinstance(admin_status_raw, Exception)
                else {}
            )
            last_change = parse(
                cast("dict[str, str]", last_change_raw)
                if not isinstance(last_change_raw, Exception)
                else {}
            )
            # sysUpTime for computing time-since-last-change
            sys_uptime_raw = await async_snmp_get(
                self.hass,
                self.host,
                self.community,
                self.snmp_port,
                CONF_OID_SYSUPTIME,
                mp_model=self.mp_model,
            )
            try:
                sys_uptime_ticks = (
                    int(sys_uptime_raw) if sys_uptime_raw is not None else None
                )
            except ValueError, TypeError:
                sys_uptime_ticks = None
            status = parse(walk_map.get("status", {}))
            speed = parse(walk_map.get("speed", {}))
            # ifHighSpeed (Mbps) — preferred over ifSpeed for 10G+ links, which
            # overflow ifSpeed's 32-bit bps gauge (ceilings at ~4.29 Gbps).
            high_speed = parse(
                cast("dict[str, str]", high_speed_raw)
                if not isinstance(high_speed_raw, Exception)
                else {}
            )
            name = parse(walk_map.get("name", {}), int_val=False)
            vlan = parse(walk_map.get("vlan", {}))
            poe_power = parse(walk_map.get("poe_power", {}))
            poe_status = parse(walk_map.get("poe_status", {}))
            poe_class_data = parse(walk_map.get("poe_class", {}))
            port_custom = parse(walk_map.get("port_custom", {}))

            def _port_in_bitmap(raw_value: str, bridge_port: int) -> bool:
                """Return True if bridge_port (1-indexed) bit is set in an SNMP OctetString bitmap."""
                try:
                    hex_str = raw_value.replace(" ", "")
                    if hex_str.startswith(("0x", "0X")):
                        hex_str = hex_str[2:]
                    bitmap_bytes = bytes.fromhex(hex_str)
                    byte_index = (bridge_port - 1) // 8
                    bit_index = 7 - ((bridge_port - 1) % 8)
                    return byte_index < len(bitmap_bytes) and bool(
                        (bitmap_bytes[byte_index] >> bit_index) & 1
                    )
                except ValueError, IndexError, TypeError:
                    return False

            # Build if_index → bridge_port mapping and fetch per-VLAN egress bitmaps in parallel.
            # dot1qPvid is indexed by dot1dBasePort (RFC 4363), not ifIndex.
            ifindex_to_bridge_port: dict[int, int] = {}
            vlan_egress_bitmaps: dict[int, str] = {}
            if self.include_vlans and self.base_oids.get("vlan"):
                bridge_walk, egress_walk = await asyncio.gather(
                    async_snmp_walk(
                        self.hass,
                        self.host,
                        self.community,
                        self.snmp_port,
                        "1.3.6.1.2.1.17.1.4.1.2",  # dot1dBasePortIfIndex (RFC 4188)
                        mp_model=self.mp_model,
                    ),
                    async_snmp_walk(
                        self.hass,
                        self.host,
                        self.community,
                        self.snmp_port,
                        "1.3.6.1.2.1.17.7.1.4.2.1.4",  # dot1qVlanCurrentEgressPorts (RFC 4363)
                        mp_model=self.mp_model,
                    ),
                )
                for b_oid, b_val in bridge_walk.items():
                    try:
                        b_port = int(b_oid.split(".")[-1])
                        b_ifidx = int(b_val)
                        ifindex_to_bridge_port[b_ifidx] = b_port
                    except ValueError, IndexError:
                        continue
                for e_oid, e_val in egress_walk.items():
                    try:
                        vlan_id = int(e_oid.split(".")[-1])
                        vlan_egress_bitmaps[vlan_id] = e_val
                    except ValueError, IndexError:
                        continue

            # Learn each edge port's linkable MAC(s) so 2026.8 links the port
            # device to whatever is on the other end. Two sources, LLDP first:
            #   * the LLDP neighbour's chassis MAC -- one stable neighbour per
            #     port (an AP or a switch). Preferred: immune to the FDB "an
            #     uplink momentarily shows a single client" flap that would
            #     misroute the link onto that client.
            #   * FDB-learned client MAC(s) -- the fallback for a port with no
            #     LLDP neighbour, capped at max_clients_to_link learned clients.
            # Each source is opt-in and adds an SNMP walk.
            ifindex_to_client_mac: dict[int, str] = {}
            ifindex_to_fdb_macs: dict[int, set[str]] = {}
            if getattr(self, "enable_port_mac_link", False):
                bridge_fdb, fdb_walk = await asyncio.gather(
                    async_snmp_walk(
                        self.hass,
                        self.host,
                        self.community,
                        self.snmp_port,
                        "1.3.6.1.2.1.17.1.4.1.2",  # dot1dBasePortIfIndex (RFC 4188)
                        mp_model=self.mp_model,
                    ),
                    async_snmp_walk(
                        self.hass,
                        self.host,
                        self.community,
                        self.snmp_port,
                        "1.3.6.1.2.1.17.7.1.2.2.1.2",  # dot1qTpFdbPort (Q-BRIDGE-MIB)
                        mp_model=self.mp_model,
                    ),
                )
                bridge_port_to_if: dict[int, int] = {}
                for b_oid, b_val in bridge_fdb.items():
                    try:
                        bridge_port_to_if[int(b_oid.split(".")[-1])] = int(b_val)
                    except ValueError, IndexError:
                        continue
                if_macs: dict[int, set[str]] = {}
                for f_oid, f_val in fdb_walk.items():
                    parts = f_oid.split(".")
                    if len(parts) < 6:
                        continue
                    try:
                        mac_octets = [int(x) for x in parts[-6:]]
                        bridge_port = int(f_val)
                    except ValueError, IndexError:
                        continue
                    # skip unlearned (port 0) and multicast/broadcast MACs
                    if bridge_port == 0 or (mac_octets[0] & 1):
                        continue
                    if_index_f = bridge_port_to_if.get(bridge_port)
                    if if_index_f is None:
                        continue
                    mac = ":".join(f"{o:02x}" for o in mac_octets)
                    if_macs.setdefault(if_index_f, set()).add(mac)
                # A MAC must also be unique across ports: a roaming client or a
                # stale FDB entry can be the sole MAC on two ports, which would
                # collide when both stamp it. Only keep MACs learned on one port.
                mac_to_ifindexes: dict[str, set[int]] = {}
                for if_index_f, macs in if_macs.items():
                    for mac in macs:
                        mac_to_ifindexes.setdefault(mac, set()).add(if_index_f)
                max_clients = max(1, getattr(self, "max_clients_to_link", 1))
                for if_index_f, macs in if_macs.items():
                    # Uplinks/trunks carry many MACs; never link those.
                    if not 1 <= len(macs) <= max_clients:
                        continue
                    unique = {m for m in macs if len(mac_to_ifindexes[m]) == 1}
                    if unique:
                        ifindex_to_fdb_macs[if_index_f] = unique
                    if len(macs) == 1 and unique:  # single-client: also the display MAC
                        ifindex_to_client_mac[if_index_f] = next(iter(unique))

            # LLDP: the neighbour's chassis MAC on each local port, plus this
            # switch's own chassis MAC (published on its device so a neighbour
            # running this integration links back to it). Local port number ==
            # ifIndex on the HP/Aruba switches this targets.
            ifindex_to_neighbor_macs: dict[int, set[str]] = {}
            switch_chassis_mac: str | None = None
            if getattr(self, "enable_port_lldp_link", False):
                lldp_rem, lldp_loc = await asyncio.gather(
                    async_snmp_walk(
                        self.hass,
                        self.host,
                        self.community,
                        self.snmp_port,
                        OID_LLDP_REM_CHASSIS_ID,
                        mp_model=self.mp_model,
                    ),
                    async_snmp_walk(
                        self.hass,
                        self.host,
                        self.community,
                        self.snmp_port,
                        OID_LLDP_LOC_CHASSIS_ID,
                        mp_model=self.mp_model,
                    ),
                )
                switch_chassis_mac = next(
                    (m for m in map(_chassis_id_to_mac, lldp_loc.values()) if m),
                    None,
                )
                lldp_if_macs: dict[int, set[str]] = {}
                for l_oid, l_val in lldp_rem.items():
                    # index tail = timeMark.lldpLocPortNum.lldpRemIndex
                    idx = l_oid[len(OID_LLDP_REM_CHASSIS_ID) + 1 :].split(".")
                    if len(idx) < 3:
                        continue
                    try:
                        loc_port = int(idx[1])
                    except ValueError:
                        continue
                    neighbor_mac = _chassis_id_to_mac(l_val)
                    if neighbor_mac is None:
                        continue
                    lldp_if_macs.setdefault(loc_port, set()).add(neighbor_mac)
                # Same one-port-per-MAC guard as the FDB path: a neighbour cabled
                # to two local ports (a LAG) must not double-stamp its MAC.
                lldp_mac_ports: dict[str, set[int]] = {}
                for lp, macs in lldp_if_macs.items():
                    for neighbor_mac in macs:
                        lldp_mac_ports.setdefault(neighbor_mac, set()).add(lp)
                for lp, macs in lldp_if_macs.items():
                    unique = {m for m in macs if len(lldp_mac_ports[m]) == 1}
                    if unique:
                        ifindex_to_neighbor_macs[lp] = unique

            # Per port the LLDP neighbour wins outright; the FDB is the fallback.
            ifindex_to_link_macs: dict[int, list[str]] = {}
            for if_index_l in set(ifindex_to_neighbor_macs) | set(ifindex_to_fdb_macs):
                ifindex_to_link_macs[if_index_l] = _select_port_link_macs(
                    ifindex_to_neighbor_macs.get(if_index_l, set()),
                    ifindex_to_fdb_macs.get(if_index_l, set()),
                )

            ports_data: dict[str, dict[str, Any]] = {}
            total_rx = total_tx = total_poe_mw = 0
            now = time.monotonic()
            new_port_counters: dict[int, tuple[int, int, float]] = {}
            new_rate_out: dict[int, tuple[int, int]] = {}
            new_poe_out: dict[int, int] = {}

            for port in self.ports:
                p = str(port)
                port_info = self.port_mapping.get(port) or {}
                if_index = port_info.get(
                    "if_index", port
                )  # fallback to port number if no mapping
                ports_data[p] = {
                    "status": "off",
                    "speed": 0,
                    "rx": 0,
                    "tx": 0,
                    "rx_bps_live": 0,
                    "tx_bps_live": 0,
                    "name": f"Port {port}",
                    "vlan": None,
                    "vlan_id_list": [],
                    "poe_power": 0,
                    "poe_status": 0,
                    "poe_class": None,
                    "port_custom": 0,
                    "admin_status": None,
                    "in_errors": 0,
                    "out_errors": 0,
                    "in_discards": 0,
                    "out_discards": 0,
                    "last_change": None,
                    "last_change_seconds": None,
                    "client_mac": ifindex_to_client_mac.get(if_index),
                    "link_macs": ifindex_to_link_macs.get(if_index, []),
                }

                # For VLAN: dot1qPvid is indexed by bridge port, not ifIndex (RFC 4363).
                vlan_bridge_port = ifindex_to_bridge_port.get(if_index, if_index)
                vlan_id_list = (
                    sorted(
                        vid
                        for vid, bitmap in vlan_egress_bitmaps.items()
                        if _port_in_bitmap(bitmap, vlan_bridge_port)
                    )
                    if vlan_egress_bitmaps
                    else []
                )

                if any(if_index in t for t in (status, speed, rx, tx, poe_power)):
                    # Prefer ifHighSpeed (Mbps) when reported; fall back to
                    # ifSpeed (bps) for legacy gear that omits the ifXTable OID.
                    hi_mbps = high_speed.get(if_index, 0)
                    if hi_mbps and hi_mbps > 0:
                        HighLowSpeed = hi_mbps * 1_000_000  # Mbps → bps
                    else:
                        HighLowSpeed = speed.get(if_index, 0)  # already bps
                    lc_dt = self._resolve_last_change(
                        if_index, sys_uptime_ticks, last_change
                    )
                    # Seconds the port has held its current state as of this
                    # poll. `last_change` is a cached/stable datetime (it must
                    # not jitter for the timestamp sensor), so the elapsed
                    # seconds are derived here freshly. The Repairs
                    # auto-manager reads `last_change_seconds` to back-date a
                    # long-down port's grace clock; without this key emitted
                    # that accelerator never fired in production.
                    lc_seconds = (
                        (dt_util.utcnow() - lc_dt).total_seconds()
                        if lc_dt is not None
                        else None
                    )
                    ports_data[p].update(
                        {
                            "status": "on" if status.get(if_index, 2) == 1 else "off",
                            "speed": HighLowSpeed,
                            "rx": (
                                hc_rx.get(if_index)
                                if if_index in hc_rx
                                else rx.get(if_index, 0)
                            ),
                            "tx": (
                                hc_tx.get(if_index)
                                if if_index in hc_tx
                                else tx.get(if_index, 0)
                            ),
                            "name": name.get(if_index, f"Port {port}"),
                            "vlan": vlan.get(vlan_bridge_port),
                            "vlan_id_list": vlan_id_list,
                            "poe_power": poe_power.get(if_index, 0),
                            "poe_status": poe_status.get(if_index, 0),
                            "poe_class": poe_class_data.get(if_index),
                            "port_custom": port_custom.get(if_index, 0),
                            "admin_status": {1: "up", 2: "down"}.get(
                                cast("int", admin_status.get(if_index))
                            ),
                            "in_errors": in_errors.get(if_index, 0),
                            "out_errors": out_errors.get(if_index, 0),
                            "in_discards": in_discards.get(if_index, 0),
                            "out_discards": out_discards.get(if_index, 0),
                            "last_change": lc_dt,
                            "last_change_seconds": lc_seconds,
                        }
                    )

                # Live per-port rate (centralized — replaces per-sensor delta tracking).
                # Uses HC counters when present, otherwise falls back to 32-bit and handles wrap.
                # With recorder decimation, the byte-counter reference advances
                # only on emit cycles, so the published bps is the exact average
                # over the full decimation window. Priority ports bypass
                # decimation — they are the user's explicit fast-path.
                cur_rx = ports_data[p]["rx"]
                cur_tx = ports_data[p]["tx"]
                using_hc = if_index in hc_rx or if_index in hc_tx
                is_priority = port in self.priority_ports
                rate_emits = is_priority or self._emit_now(f"rate:{port}")
                held_rx_bps, held_tx_bps = self._port_rate_out.get(if_index, (0, 0))
                prev = self._prev_port_counters.get(if_index)
                if prev is None:
                    # First sighting: seed reference, no rate yet.
                    new_port_counters[if_index] = (cur_rx, cur_tx, now)
                    rx_bps_live, tx_bps_live = held_rx_bps, held_tx_bps
                elif rate_emits:
                    prev_rx, prev_tx, prev_ts = prev
                    dt = now - prev_ts
                    if dt > 0:
                        delta_rx = cur_rx - prev_rx
                        delta_tx = cur_tx - prev_tx
                        # Wrap handling for 32-bit counters near the boundary
                        if delta_rx < 0 and not using_hc and prev_rx > 3_000_000_000:
                            delta_rx = (4_294_967_296 - prev_rx) + cur_rx
                        if delta_tx < 0 and not using_hc and prev_tx > 3_000_000_000:
                            delta_tx = (4_294_967_296 - prev_tx) + cur_tx
                        # Negative remaining => counter reset; drop the rate this tick
                        rx_bps_live = int(delta_rx * 8 / dt) if delta_rx >= 0 else 0
                        tx_bps_live = int(delta_tx * 8 / dt) if delta_tx >= 0 else 0
                        MAX_SAFE_BPS = 20_000_000_000
                        if rx_bps_live < 0 or rx_bps_live > MAX_SAFE_BPS:
                            rx_bps_live = held_rx_bps
                        if tx_bps_live < 0 or tx_bps_live > MAX_SAFE_BPS:
                            tx_bps_live = held_tx_bps
                    else:
                        rx_bps_live, tx_bps_live = held_rx_bps, held_tx_bps
                    new_port_counters[if_index] = (cur_rx, cur_tx, now)
                else:
                    # Non-emit cycle: keep reference unadvanced and hold the
                    # last published rate so the recorder dedupes it.
                    new_port_counters[if_index] = prev
                    rx_bps_live, tx_bps_live = held_rx_bps, held_tx_bps
                new_rate_out[if_index] = (rx_bps_live, tx_bps_live)
                ports_data[p]["rx_bps_live"] = rx_bps_live
                ports_data[p]["tx_bps_live"] = tx_bps_live

                # PoE power: decimated with "last-seen" semantics — refresh
                # the published value on emit cycles, hold it otherwise.
                cur_poe = poe_power.get(if_index, 0)
                prev_poe = self._port_poe_out.get(if_index)
                poe_emits = is_priority or self._emit_now(f"poe:{port}")
                if prev_poe is None or poe_emits:
                    out_poe = cur_poe
                else:
                    out_poe = prev_poe
                new_poe_out[if_index] = out_poe
                ports_data[p]["poe_power"] = out_poe

                total_rx += cur_rx
                total_tx += cur_tx
                # Aggregate from held values so the Total PoE sensor matches
                # what individual port sensors are currently publishing.
                total_poe_mw += out_poe

            # Replace counters dict so removed ports stop accumulating stale state.
            self._prev_port_counters = new_port_counters
            self._port_rate_out = new_rate_out
            self._port_poe_out = new_poe_out

            # Total bandwidth (Mbps): decimated identically to per-port rates.
            # The reference advances only on emit cycles so the published
            # value is the average over the full decimation window. Between
            # emits the held value is re-published and the recorder dedupes.
            current_total_bytes = total_rx + total_tx
            bandwidth_emits = self._emit_now("total_bandwidth")
            if self._bandwidth_ref is None:
                # First sighting: seed.
                self._bandwidth_ref = (current_total_bytes, now)
                bandwidth_mbps = self._held_bandwidth_mbps
            elif bandwidth_emits:
                prev_bytes, prev_ts = self._bandwidth_ref
                delta_total = current_total_bytes - prev_bytes
                if delta_total < 0:
                    using_hc = bool(hc_rx or hc_tx)
                    if using_hc:
                        # 64-bit: treat negative as reset.
                        delta_total = 0
                    else:
                        # 32-bit wrap at 2^32 bytes (~4GB).
                        MAX32 = 4_294_967_296
                        if prev_bytes > 3_000_000_000:
                            delta_total = (MAX32 - prev_bytes) + current_total_bytes
                        else:
                            delta_total = 0
                dt = now - prev_ts
                if dt > 0:
                    bandwidth_mbps = round((delta_total * 8) / (1024 * 1024) / dt, 2)
                else:
                    bandwidth_mbps = self._held_bandwidth_mbps
                self._bandwidth_ref = (current_total_bytes, now)
                self._held_bandwidth_mbps = bandwidth_mbps
            else:
                # Non-emit cycle: hold the previously published value.
                bandwidth_mbps = self._held_bandwidth_mbps
            # === SYSTEM OIDs ===
            raw_system = await async_snmp_bulk(
                self.hass,
                self.host,
                self.community,
                self.snmp_port,
                [oid for oid in self.system_oids.values() if oid],
                mp_model=self.mp_model,
            )

            def get(oid_key: str) -> str | None:
                oid = self.system_oids.get(oid_key)
                return next(
                    (v for k, v in raw_system.items() if oid and k.startswith(oid)),
                    None,
                )

            memory_raw = get("memory")
            memory_total_raw = get("memory_total")
            if memory_raw is not None and memory_total_raw is not None:
                try:
                    memory_value: float | str | None = (
                        round(float(memory_raw) / float(memory_total_raw) * 100, 1)
                        if float(memory_total_raw) > 0
                        else None
                    )
                except ValueError, TypeError:
                    memory_value = memory_raw
            else:
                memory_value = memory_raw

            system = {
                "cpu": get("cpu"),
                "memory": memory_value,
                "hostname": get("hostname"),
                "uptime": get("uptime"),
                "firmware": get("firmware"),
                "poe_total_watts": (
                    round(total_poe_mw / 1000.0, 2) if total_poe_mw > 0 else None
                ),
                "custom": get("custom"),
                "boot_time": self._resolve_boot_time(sys_uptime_ticks),
                "chassis_mac": switch_chassis_mac,
            }

            # HP/Aruba auto-detection: fill in cpu/memory/firmware if not manually configured.
            # Also attempt when manufacturer is unknown (handles entries created before
            # manufacturer detection was added — OIDs return None on non-HP switches).
            # Note: is_hp / is_unknown_manufacturer already computed above for PoE detection.
            if is_hp or is_unknown_manufacturer:
                want_cpu = (
                    not self.system_oids.get("cpu", "").strip()
                    and system.get("cpu") is None
                )
                want_memory = (
                    not self.system_oids.get("memory", "").strip()
                    and system.get("memory") is None
                )
                want_firmware = (
                    not self.system_oids.get("firmware", "").strip()
                    and system.get("firmware") is None
                )

                async def _hp_get(oid: str, wanted: bool) -> str | None:
                    if not wanted:
                        return None
                    return await async_snmp_get(
                        self.hass,
                        self.host,
                        self.community,
                        self.snmp_port,
                        oid,
                        mp_model=self.mp_model,
                    )

                # Each fallback depends only on the system bulk above, not on
                # the others, so they go out together in one round trip.
                hp_cpu, hp_used, hp_total, hp_fw = await asyncio.gather(
                    _hp_get(HP_OID_CPU_REALTIME, want_cpu),
                    _hp_get(HP_OID_MEMORY_USED, want_memory),
                    _hp_get(HP_OID_MEMORY_TOTAL, want_memory),
                    _hp_get(HP_OID_FIRMWARE, want_firmware),
                )
                if hp_cpu is not None:
                    system["cpu"] = hp_cpu
                if hp_used is not None and hp_total is not None:
                    try:
                        system["memory"] = (
                            round(float(hp_used) / float(hp_total) * 100, 1)
                            if float(hp_total) > 0
                            else None
                        )
                    except ValueError, TypeError:
                        pass
                if hp_fw is not None:
                    system["firmware"] = str(hp_fw).strip() or system["firmware"]

            # PoE budget (RFC 3621) + ENTITY-SENSOR-MIB (RFC 3433) — all in parallel
            (
                poe_budget_raw,
                ent_type_raw,
                ent_value_raw,
                ent_opstatus_raw,
                ent_name_raw,
            ) = await asyncio.gather(
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_POE_BUDGET_TOTAL,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_ENT_SENSOR_TYPE,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_ENT_SENSOR_VALUE,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_ENT_SENSOR_OPSTATUS,
                    mp_model=self.mp_model,
                ),
                async_snmp_walk(
                    self.hass,
                    self.host,
                    self.community,
                    self.snmp_port,
                    CONF_OID_ENT_PHYSICAL_NAME,
                    mp_model=self.mp_model,
                ),
                return_exceptions=True,
            )

            def _first_int(raw: Any) -> int | None:
                if isinstance(raw, Exception) or not raw:
                    return None
                for v in raw.values():
                    try:
                        return int(v)
                    except ValueError, TypeError:
                        pass
                return None

            system["poe_budget_watts"] = _first_int(poe_budget_raw)

            # Parse ENTITY-SENSOR-MIB walks: OID suffix is the entity index
            def _ent_parse(raw: Any) -> dict[int, str]:
                if isinstance(raw, Exception) or not raw:
                    return {}
                out = {}
                for oid, val in raw.items():
                    try:
                        out[int(oid.split(".")[-1])] = val
                    except ValueError, IndexError:
                        continue
                return out

            ent_types = _ent_parse(ent_type_raw)
            ent_values = _ent_parse(ent_value_raw)
            ent_opstatus = _ent_parse(ent_opstatus_raw)
            ent_names = _ent_parse(ent_name_raw)

            # Temperature: entPhySensorType == 8 (celsius, RFC 3433 §4).
            # Assumes scale=units and precision=0 — standard for switch thermal sensors.
            temperature_celsius = None
            for entity_id, sensor_type in ent_types.items():
                try:
                    if int(sensor_type) == 8:
                        raw_val = ent_values.get(entity_id)
                        if raw_val is not None:
                            temperature_celsius = float(raw_val)
                            break
                except ValueError, TypeError:
                    continue

            # Fans: entPhySensorType == 1 (other — used by HP/Aruba fans) or 10 (rpm).
            # Use entPhySensorOperStatus: 1=ok, 2=unavailable.
            fans = []
            for entity_id, sensor_type in sorted(ent_types.items()):
                try:
                    if int(sensor_type) in (1, 10):
                        op_status = int(ent_opstatus.get(entity_id, 0))
                        fan_name = str(ent_names.get(entity_id, f"Fan {entity_id}"))
                        fans.append(
                            {
                                "entity_id": entity_id,
                                "name": fan_name,
                                "oper_status": op_status,
                                "ok": op_status == 1,
                            }
                        )
                except ValueError, TypeError:
                    continue

            system["temperature_celsius"] = temperature_celsius
            system["fans"] = fans

            return SwitchPortData(
                ports=ports_data, bandwidth_mbps=bandwidth_mbps, system=system
            )

        except UpdateFailed:
            raise
        except Exception as err:
            _LOGGER.exception("Update failed for %s", self.host)
            raise UpdateFailed(str(err)) from err

    async def _fast_update(self) -> SwitchPortData:
        """Targeted refresh of priority ports between full polls.

        Issues GETs for rx/tx (HC counters), oper status, and PoE power for
        each priority port and merges the result into the most recent full
        snapshot. Everything else (system info, VLANs, entity sensors,
        total bandwidth) is preserved from the previous tick.
        """
        prev = self.data
        if prev is None:
            return await self._full_update()

        # Resolve priority port → if_index, skipping any not currently monitored.
        priority_ifindex: dict[int, int] = {}
        for port in self.priority_ports:
            if port not in self.ports:
                continue
            port_info = self.port_mapping.get(port) or {}
            priority_ifindex[port] = port_info.get("if_index", port)

        if not priority_ifindex:
            return prev

        status_oid = self.base_oids.get("status") or ""
        poe_oid = self.base_oids.get("poe_power") or ""

        plans: list[tuple[int, int, str, str]] = []  # (port, if_index, kind, oid)
        for port, if_index in priority_ifindex.items():
            plans.append(
                (port, if_index, "hc_rx", f"{CONF_OID_IFHCINOCTETS}.{if_index}")
            )
            plans.append(
                (port, if_index, "hc_tx", f"{CONF_OID_IFHCOUTOCTETS}.{if_index}")
            )
            if status_oid:
                plans.append((port, if_index, "status", f"{status_oid}.{if_index}"))
            if poe_oid:
                plans.append((port, if_index, "poe_power", f"{poe_oid}.{if_index}"))

        results = await async_snmp_bulk(
            self.hass,
            self.host,
            self.community,
            self.snmp_port,
            [p[3] for p in plans],
            mp_model=self.mp_model,
        )

        if all(results.get(p[3]) is None for p in plans):
            # Same rule as the full poll: nothing answered, so the switch is
            # down or cannot be resolved. Fail instead of re-publishing the
            # previous snapshot as if it were current.
            raise UpdateFailed(f"No SNMP data from {self.host}")
        new_ports = {p: dict(v) for p, v in prev.ports.items()}
        for port, if_index, kind, oid in plans:
            val = results.get(oid)
            if val is None:
                continue
            pkey = str(port)
            port_dict = new_ports.get(pkey)
            if port_dict is None:
                continue
            try:
                if kind == "hc_rx":
                    port_dict["rx"] = int(val)
                elif kind == "hc_tx":
                    port_dict["tx"] = int(val)
                elif kind == "status":
                    port_dict["status"] = "on" if int(val) == 1 else "off"
                elif kind == "poe_power":
                    port_dict["poe_power"] = int(val)
            except ValueError, TypeError:
                continue

        # Recompute live per-port rates against the previous counter snapshot.
        now = time.monotonic()
        MAX_SAFE_BPS = 20_000_000_000
        for port, if_index in priority_ifindex.items():
            pkey = str(port)
            port_dict = new_ports.get(pkey)
            if port_dict is None:
                continue
            cur_rx = port_dict.get("rx", 0)
            cur_tx = port_dict.get("tx", 0)
            prev_counters = self._prev_port_counters.get(if_index)
            if prev_counters is not None:
                prev_rx, prev_tx, prev_ts = prev_counters
                dt = now - prev_ts
                if dt > 0:
                    delta_rx = cur_rx - prev_rx
                    delta_tx = cur_tx - prev_tx
                    rx_bps_live = int(delta_rx * 8 / dt) if delta_rx >= 0 else 0
                    tx_bps_live = int(delta_tx * 8 / dt) if delta_tx >= 0 else 0
                    if 0 <= rx_bps_live <= MAX_SAFE_BPS:
                        port_dict["rx_bps_live"] = rx_bps_live
                    if 0 <= tx_bps_live <= MAX_SAFE_BPS:
                        port_dict["tx_bps_live"] = tx_bps_live
            self._prev_port_counters[if_index] = (cur_rx, cur_tx, now)

        return SwitchPortData(
            ports=new_ports,
            bandwidth_mbps=prev.bandwidth_mbps,
            system=prev.system,
        )


# =============================================================================
# Entities
# =============================================================================
def _devinfo_key(desired: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
    """A hashable, order-stable key for a desired-device-info spec.

    Sets (MAC connection sets) are frozen to tuples so the whole spec can be
    compared cheaply against the last-applied spec to decide whether any
    registry work is needed this tick.
    """
    items: list[tuple[str, Any]] = []
    for k in sorted(desired):
        v = desired[k]
        if isinstance(v, (set, frozenset)):
            v = tuple(sorted(v))
        items.append((k, v))
    return tuple(items)


class _DeviceInfoReconciler:
    """Keep an entity's dynamic device-registry fields in sync cheaply.

    The naive pattern — call ``async_get_device`` and ``async_update_device``
    on every coordinator tick — is doubly expensive on modern HA: the lookup
    goes through the deprecated ``device_registry.async_get_device`` (which runs
    ``frame.report_usage`` and walks the whole Python stack on every call), and
    it churns the registry even when nothing changed. With many per-port /
    per-client devices that dominates the event loop.

    This mixin instead:
      * resolves the entity's device id **once** (from the entity's own
        registry entry, falling back to a single non-deprecated
        ``async_get_device_by_identifier`` lookup) and caches it;
      * on each tick compares the *desired* spec to the last-applied one and
        does **zero** registry access when unchanged;
      * only on a real change reads the current entry by id (cheap, no
        ``report_usage``) and writes exactly the fields that differ;
      * subscribes to registry updates for its own device so an **external**
        edit (someone renames it, another integration touches it, or it is
        removed) invalidates the cache and is re-asserted on the next tick;
      * replaces the deprecated ``merge_connections`` with a read-union
        ``new_connections`` write.

    Subclasses implement :meth:`_reconcile_config_entry_id`,
    :meth:`_reconcile_identifier` and :meth:`_reconcile_desired`.
    """

    # Populated lazily; declared for mypy.
    hass: HomeAssistant
    registry_entry: Any
    _device_id: str | None = None
    _applied_key: tuple[tuple[str, Any], ...] | None = None
    _unsub_devreg: CALLBACK_TYPE | None = None

    # --- hooks the subclass provides -------------------------------------
    @property
    def _reconcile_config_entry_id(self) -> str:
        raise NotImplementedError

    def _reconcile_identifier(self) -> tuple[str, str]:
        raise NotImplementedError

    def _reconcile_desired(self) -> dict[str, Any] | None:
        """Return the desired dynamic device fields, or None to skip.

        Recognised keys: ``name``, ``model``, ``sw_version``,
        ``serial_number`` (scalars compared to the entry); ``via_identifier``
        (a ``(domain, id)`` tuple or ``None`` — resolved to ``via_device_id``);
        ``mac_connections`` (a set of MAC connection tuples) with optional
        ``mac_mode`` = ``"replace"`` (default) or ``"add"``.
        """
        raise NotImplementedError

    # --- plumbing --------------------------------------------------------
    @callback
    def _ensure_devreg_subscription(self) -> None:
        """Resolve and cache the device id, subscribing to its updates once."""
        if self._device_id is not None:
            return
        did: str | None = None
        reg = self.registry_entry
        if reg is not None:
            did = reg.device_id
        if did is None:
            dev_reg = device_registry.async_get(self.hass)
            entry = dev_reg.async_get_device_by_identifier(
                self._reconcile_identifier(), self._reconcile_config_entry_id
            )
            did = entry.id if entry else None
        if did is None:
            return
        self._device_id = did
        if self._unsub_devreg is None:
            self._unsub_devreg = async_track_device_registry_updated_event(
                self.hass, did, self._on_devreg_updated
            )

    @callback
    def _on_devreg_updated(self, event: Event[EventDeviceRegistryUpdatedData]) -> None:
        """React to an external change to our device.

        We only invalidate the cache here; the actual re-assert happens on the
        next coordinator tick. That keeps all writes on the coordinator cadence
        (at most one per tick) and avoids an event-driven write loop, while
        still correcting an external edit promptly.
        """
        if event.data["action"] == "remove":
            # The device is gone: drop the id AND tear down the now-dead
            # subscription, so _ensure_devreg_subscription re-resolves and
            # re-subscribes if a device with the same identifier is recreated.
            self._stop_devinfo_reconcile()
            self._device_id = None
        self._applied_key = None

    @callback
    def _stop_devinfo_reconcile(self) -> None:
        if self._unsub_devreg is not None:
            self._unsub_devreg()
            self._unsub_devreg = None

    @callback
    def _reconcile_device_info(self) -> None:
        self._ensure_devreg_subscription()
        if self._device_id is None:
            return
        desired = self._reconcile_desired()
        if desired is None:
            return
        key = _devinfo_key(desired)
        if key == self._applied_key:
            return  # nothing changed → no registry access at all

        dev_reg = device_registry.async_get(self.hass)
        # Our devices are main devices; exclude child devices so the returned
        # type is DeviceEntry (which carries connections/via_device_id).
        entry = dev_reg.async_get(self._device_id, include_child_devices=False)
        if entry is None:
            # Device vanished; drop the dead subscription too so we re-resolve
            # and re-subscribe on a later tick.
            self._stop_devinfo_reconcile()
            self._device_id = None
            self._applied_key = None
            return

        kwargs: dict[str, Any] = {}
        for field in ("name", "model", "sw_version", "serial_number"):
            if field in desired and getattr(entry, field) != desired[field]:
                kwargs[field] = desired[field]

        # Resolve the parent link. via_identifier of None means "no parent" —
        # clear any existing link. A named-but-unresolved parent (not yet in the
        # registry) must leave an existing link untouched and defer caching so we
        # retry — never clear a good link over a transient resolution miss.
        via_incomplete = False
        if "via_identifier" in desired:
            via_ident = desired["via_identifier"]
            if via_ident is None:
                if entry.via_device_id is not None:
                    kwargs["via_device_id"] = None
            else:
                via = dev_reg.async_get_device_by_identifier(
                    via_ident, self._reconcile_config_entry_id
                )
                if via is None:
                    via_incomplete = True  # parent pending — leave link, retry
                elif entry.via_device_id != via.id:
                    kwargs["via_device_id"] = via.id

        conn_update: set[tuple[str, str]] | None = None
        if "mac_connections" in desired:
            desired_macs: set[tuple[str, str]] = desired["mac_connections"]
            current_macs = {
                (t, v)
                for t, v in entry.connections
                if t == device_registry.CONNECTION_NETWORK_MAC
            }
            if desired.get("mac_mode") == "add":
                target_macs = current_macs | desired_macs
            else:
                target_macs = desired_macs
            if current_macs != target_macs:
                non_mac = {
                    (t, v)
                    for t, v in entry.connections
                    if t != device_registry.CONNECTION_NETWORK_MAC
                }
                conn_update = non_mac | target_macs

        # Apply scalar/link fields and MAC connections as SEPARATE writes: a
        # routine connection collision (a client roaming between ports) must not
        # drop a bundled rename, and a failed write must not be cached as applied
        # — otherwise the entity would never retry once the conflict clears,
        # permanently stranding e.g. a port unlinked from its client.
        write_ok = True
        if kwargs:
            try:
                dev_reg.async_update_device(self._device_id, **kwargs)
            except HomeAssistantError as err:
                write_ok = False
                _LOGGER.debug(
                    "Device info reconcile failed for %s: %s", self._device_id, err
                )
        if conn_update is not None:
            try:
                dev_reg.async_update_device(
                    self._device_id, new_connections=conn_update
                )
            except HomeAssistantError as err:
                # e.g. a MAC we tried to add is already on another device in the
                # same config entry; it may free up later, so leave the spec
                # uncached to retry.
                write_ok = False
                _LOGGER.debug(
                    "Connection reconcile failed for %s: %s", self._device_id, err
                )
        # Cache the applied spec only when every attempted write succeeded and
        # the parent link resolved — otherwise leave it so the next tick retries.
        if write_ok and not via_incomplete:
            self._applied_key = key


class SwitchPortBaseEntity(_DeviceInfoReconciler, SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    # Set in async_added_to_hass; declared here so mypy knows they may be
    # absent/None (the hasattr + truthy guards below rely on that).
    _unsub_coordinator: Callable[[], None] | None
    _unsub_devinfo: Callable[[], None] | None

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        self.coordinator = coordinator
        self.entry_id = entry_id

        # STATIC DEVICE INFO (never changes)
        sys_info = coordinator.data.system if coordinator.data else {}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_{self.coordinator.host}")},
            connections=set(),
            name=f"Switch {self.coordinator.host}",  # temporary before SNMP poll
            manufacturer=sys_info.get("manufacturer") or "Generic SNMP",
            model=sys_info.get("model") or f"{entry_id}",  # updated dynamically later
            sw_version=sys_info.get("firmware"),  # updated dynamically later
        )

    @property
    def available(self) -> bool:
        """Return True only if we have data."""
        try:
            return (
                self.coordinator.last_update_success
                and self.coordinator.data is not None
            )
        except AttributeError:
            _LOGGER.error("Entity not available")
            return False

    async def async_will_remove_from_hass(self) -> None:
        if hasattr(self, "_unsub_coordinator") and self._unsub_coordinator:
            self._unsub_coordinator()
        if hasattr(self, "_unsub_devinfo") and self._unsub_devinfo:
            self._unsub_devinfo()
        self._stop_devinfo_reconcile()
        await super().async_will_remove_from_hass()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._unsub_coordinator = self.coordinator.async_add_listener(
            self.async_write_ha_state
        )
        # Keep the switch device's dynamic fields (hostname/model/firmware and
        # our own chassis MAC) in sync, but only touch the registry when they
        # actually change — see _DeviceInfoReconciler.
        self._unsub_devinfo = self.coordinator.async_add_listener(
            self._reconcile_device_info
        )
        if self.coordinator.data:
            self._reconcile_device_info()

    # --- _DeviceInfoReconciler hooks ---
    @property
    def _reconcile_config_entry_id(self) -> str:
        return self.entry_id

    def _reconcile_identifier(self) -> tuple[str, str]:
        return (DOMAIN, f"{self.entry_id}_{self.coordinator.host}")

    def _reconcile_desired(self) -> dict[str, Any] | None:
        if not self.coordinator.data:
            return None
        system = self.coordinator.data.system
        raw_hostname = system.get("hostname") or ""
        desired: dict[str, Any] = {
            "name": raw_hostname.strip() or f"Switch {self.coordinator.host}",
            "model": system.get("model") or "",
            "sw_version": system.get("firmware"),
        }
        # Publish our own chassis MAC (additively) so a neighbour switch running
        # this integration, which stamps this MAC on its uplink port, links that
        # port back to this device.
        chassis_mac = system.get("chassis_mac")
        if chassis_mac:
            desired["mac_connections"] = {
                (
                    device_registry.CONNECTION_NETWORK_MAC,
                    device_registry.format_mac(chassis_mac),
                )
            }
            desired["mac_mode"] = "add"
        return desired


# --- Aggregate and Port Sensors ---
class TotalPoESensor(SwitchPortBaseEntity):
    _attr_name = "Total PoE Power"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_total_poe"

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return 0
        try:
            val = self.coordinator.data.system.get("poe_total_watts")
            return float(val) if val is not None else None
        except ValueError, TypeError:
            return 0


class PoEBudgetTotalSensor(SwitchPortBaseEntity):
    """Total PoE power budget from pethMainPsePower (RFC 3621)."""

    _attr_name = "PoE Budget Total"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:lightning-bolt"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_poe_budget_total"

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.system.get("poe_budget_watts")


class BandwidthSensor(SwitchPortBaseEntity):
    """Total bandwidth sensor."""

    _attr_name = "Total Bandwidth"
    _attr_native_unit_of_measurement = UnitOfDataRate.MEGABITS_PER_SECOND
    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_icon = "mdi:speedometer"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id_suffix = "total_bandwidth_mbps"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return 0
        try:
            val = self.coordinator.data.bandwidth_mbps
            return float(val) if val is not None else None
        except ValueError, TypeError:
            return 0


class FirmwareSensor(SwitchPortBaseEntity):
    _attr_name = "Firmware"
    _attr_icon = "mdi:chip"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_firmware"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return ""
        try:
            return self.coordinator.data.system.get("firmware")
        except ValueError, TypeError:
            return ""


# =============================================================================
# Per-port device pattern — each port is a sub-device of the switch
# =============================================================================
class SwitchPortPerPortBaseEntity(_DeviceInfoReconciler, SensorEntity):
    """Base for entities attached to a per-port sub-device.

    Each port becomes its own device in the registry, linked to the parent
    switch via `via_device`. Mirrors the AP/radio device pattern from
    ha-aruba-ap so per-port data can be browsed and consumed individually.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, coordinator: SwitchPortCoordinator, entry_id: str, port: int
    ) -> None:
        self.coordinator = coordinator
        self.entry_id = entry_id
        self.port = str(port)
        self._port_int = int(port)
        self._unsub: Callable[[], None] | None = None
        self._unsub_devinfo: Callable[[], None] | None = None

        port_identifier = (DOMAIN, f"{entry_id}_{coordinator.host}_port_{port}")
        port_info = coordinator.port_mapping.get(int(port), {}) or {}
        port_name = (
            self._port_data().get("name") if coordinator.data else port_info.get("name")
        )
        switch_label = self._switch_label()
        device_name = f"{switch_label} / Port {port}"
        if port_name and port_name != f"Port {port}":
            device_name = f"{switch_label} / Port {port} ({port_name})"

        manufacturer = getattr(coordinator, "manufacturer", None) or "Generic SNMP"
        model_bits = []
        if port_info.get("is_sfp"):
            model_bits.append("SFP")
        elif port_info.get("is_copper"):
            model_bits.append("Copper")
        if port_info.get("if_descr"):
            model_bits.append(port_info["if_descr"])
        model = " / ".join(model_bits) if model_bits else None

        # Link an edge port to the device(s) on the other end via their MAC(s):
        # the LLDP neighbour (an AP/switch) or the FDB-learned client(s).
        connections = self._desired_mac_connections(self._port_data() or {})

        # NB: the parent link (``via_device``) is set by the reconciler as
        # ``via_device_id`` — 2026.9 dropped ``via_device`` from DeviceInfo, and
        # resolving the parent by id also avoids re-linking churn.
        self._attr_device_info = DeviceInfo(
            identifiers={port_identifier},
            connections=connections,
            name=device_name,
            manufacturer=manufacturer,
            model=model,
        )

    def _switch_label(self) -> str:
        if self.coordinator.data:
            hostname = (self.coordinator.data.system.get("hostname") or "").strip()
            if hostname:
                return hostname
        return (
            getattr(self.coordinator, "device_name", None)
            or f"Switch {self.coordinator.host}"
        )

    def _port_data(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        return self.coordinator.data.ports.get(self.port, {}) or {}

    @staticmethod
    def _desired_mac_connections(port_data: dict[str, Any]) -> set[tuple[str, str]]:
        """The port's linkable MAC connections.

        Prefers the LLDP/FDB link set (``link_macs``); falls back to the legacy
        single ``client_mac`` when ``link_macs`` is absent (older coordinator
        data or a test fixture). MACs are canonicalised via format_mac so the
        registry matches them to the device carrying the same MAC.
        """
        macs = port_data.get("link_macs")
        if macs is None:
            client_mac = port_data.get("client_mac")
            macs = [client_mac] if client_mac else []
        return {
            (device_registry.CONNECTION_NETWORK_MAC, device_registry.format_mac(m))
            for m in macs
            if m
        }

    @property
    def available(self) -> bool:
        return (
            self.coordinator.last_update_success and self.coordinator.data is not None
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._unsub = self.coordinator.async_add_listener(self.async_write_ha_state)
        # Keep the port device's name and MAC links in sync, but only touch the
        # registry when they actually change — see _DeviceInfoReconciler.
        self._unsub_devinfo = self.coordinator.async_add_listener(
            self._reconcile_device_info
        )
        if self.coordinator.data:
            self._reconcile_device_info()

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub is not None:
            self._unsub()
        if self._unsub_devinfo is not None:
            self._unsub_devinfo()
        self._stop_devinfo_reconcile()
        await super().async_will_remove_from_hass()

    # --- _DeviceInfoReconciler hooks ---
    @property
    def _reconcile_config_entry_id(self) -> str:
        return self.entry_id

    def _reconcile_identifier(self) -> tuple[str, str]:
        return (DOMAIN, f"{self.entry_id}_{self.coordinator.host}_port_{self.port}")

    def _reconcile_desired(self) -> dict[str, Any] | None:
        if not self.coordinator.data:
            return None
        port_name = (self._port_data().get("name") or "").strip()
        switch_label = self._switch_label()
        new_name = f"{switch_label} / Port {self.port}"
        if port_name and port_name != f"Port {self.port}":
            new_name = f"{switch_label} / Port {self.port} ({port_name})"
        # Reconcile the port's MAC links to exactly the current link set (the
        # LLDP neighbour, or the FDB client(s)): the reconciler prunes any
        # previously-stamped MAC not in this set, so a port that saw a different
        # neighbour/client before is not left linked to every host ever seen on
        # it. Cross-entry shared MACs link without colliding; the
        # one-port-per-MAC dedup keeps a MAC on one port. Non-MAC connections
        # are preserved untouched.
        return {
            "name": new_name,
            "via_identifier": (DOMAIN, f"{self.entry_id}_{self.coordinator.host}"),
            "mac_connections": self._desired_mac_connections(self._port_data()),
            "mac_mode": "replace",
        }


class PortStatusSensor(SwitchPortPerPortBaseEntity):
    """Port link state (on/off) — the recorded anchor of the per-port device.

    Intentionally state-only: its value changes only on a real link
    transition, so its recorder history is just genuine up/down events.
    The volatile telemetry blob lives on the companion ``PortInfoSensor``
    — that's what the frontend card reads.
    """

    def __init__(
        self, coordinator: SwitchPortCoordinator, entry_id: str, port: int
    ) -> None:
        super().__init__(coordinator, entry_id, port)
        self._attr_name = "Status"
        self._attr_unique_id = f"{entry_id}_{coordinator.host}_port_{port}_status"
        self._attr_icon = "mdi:lan"

    @property
    def native_value(self) -> str | None:
        return self._port_data().get("status") or ""

    @property
    def icon(self) -> str | None:
        return "mdi:lan-connect" if self.native_value == "on" else "mdi:lan-disconnect"


class PortInfoSensor(SwitchPortPerPortBaseEntity):
    """Per-port telemetry carrier — the frontend card's data source.

    Holds the full live attribute payload (rates, PoE, errors, VLAN, last
    change, etc.) so the per-port ``Status`` entity can stay state-only.
    Its attributes change every poll; its state is the (near-static) port
    name. To keep this churn out of the database, exclude this entity in
    your Home Assistant ``recorder:`` config, e.g.::

        recorder:
          exclude:
            entity_globs:
              - sensor.*_port_*_info

    The data stays fully live for the card, templates and the websocket
    regardless — the exclusion only affects history/logbook persistence.
    """

    def __init__(
        self, coordinator: SwitchPortCoordinator, entry_id: str, port: int
    ) -> None:
        super().__init__(coordinator, entry_id, port)
        self._attr_name = "Info"
        self._attr_unique_id = f"{entry_id}_{coordinator.host}_port_{port}_info"
        self._attr_icon = "mdi:information-outline"

    @property
    def native_value(self) -> str | None:
        # Near-static (changes only if the port is renamed on the switch),
        # so the state itself contributes ~no recorder rows either.
        return self._port_data().get("name") or f"Port {self.port}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        p = self._port_data()
        if not p:
            return {}
        raw_rx_bytes = p.get("rx", 0) or 0
        raw_tx_bytes = p.get("tx", 0) or 0
        port_info = self.coordinator.port_mapping.get(self._port_int, {}) or {}
        has_poe = (
            p.get("poe_power", 0) > 0
            or p.get("poe_status", 0) > 0
            or self.coordinator.base_oids.get("poe_power")
            or self.coordinator.base_oids.get("poe_status")
        )
        last_change = p.get("last_change")
        attrs = {
            "port_name": p.get("name"),
            "speed_bps": p.get("speed"),
            # Legacy — kept for old cards / backward compatibility
            "rx_bps": raw_rx_bytes * 8,
            "tx_bps": raw_tx_bytes * 8,
            "rx_bps_live": p.get("rx_bps_live", 0),
            "tx_bps_live": p.get("tx_bps_live", 0),
            "is_sfp": bool(port_info.get("is_sfp", False)),
            "is_copper": bool(port_info.get("is_copper", True)),
            "interface": port_info.get("if_descr"),
            "custom": p.get("port_custom"),
            "admin_status": p.get("admin_status"),
            "in_errors": p.get("in_errors", 0),
            "out_errors": p.get("out_errors", 0),
            "in_discards": p.get("in_discards", 0),
            "out_discards": p.get("out_discards", 0),
            "last_change": (
                last_change.isoformat() if last_change is not None else None
            ),
        }
        if self.coordinator.include_vlans:
            if p.get("vlan") is not None:
                attrs["vlan_id"] = p["vlan"]
            if p.get("vlan_id_list"):
                attrs["vlan_id_list"] = p["vlan_id_list"]
        if has_poe:
            attrs.update(
                {
                    "poe_power_watts": round((p.get("poe_power") or 0) / 1000.0, 2),
                    "poe_enabled": p.get("poe_status") == 3,
                    "poe_class": p.get("poe_class"),
                }
            )
        return attrs


# --- Per-port description-based sensors --------------------------------------


@dataclass(frozen=True)
class PortSensorDescription:
    """Describes a single per-port sensor attached to the port sub-device."""

    key: str
    name: str
    value_fn: Callable[[SwitchPortPerPortBaseEntity, dict[str, Any]], Any]
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    icon: str = "mdi:ethernet"
    enabled_default: bool = True
    poe_only: bool = False
    vlan_only: bool = False
    suggested_display_precision: int | None = None


def _poe_power_watts(_e: SwitchPortPerPortBaseEntity, p: dict[str, Any]) -> float:
    raw = p.get("poe_power")
    return round(raw / 1000.0, 2) if raw else 0.0


def _admin_status_value(_e: SwitchPortPerPortBaseEntity, p: dict[str, Any]) -> Any:
    return p.get("admin_status")


def _link_speed_mbps(_e: SwitchPortPerPortBaseEntity, p: dict[str, Any]) -> int:
    sp = p.get("speed") or 0
    # Coordinator already converts <100000 (treated as Mbps) to bps. Convert to Mbps for display.
    return int(sp / 1_000_000) if sp else 0


PORT_SENSOR_DESCRIPTIONS: tuple[PortSensorDescription, ...] = (
    PortSensorDescription(
        "link_speed",
        "Link Speed",
        _link_speed_mbps,
        unit=UnitOfDataRate.MEGABITS_PER_SECOND,
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:speedometer",
        suggested_display_precision=0,
    ),
    PortSensorDescription(
        "rx_rate",
        "RX Rate",
        lambda _e, p: p.get("rx_bps_live") or 0,
        unit=UnitOfDataRate.BITS_PER_SECOND,
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:download-network",
    ),
    PortSensorDescription(
        "tx_rate",
        "TX Rate",
        lambda _e, p: p.get("tx_bps_live") or 0,
        unit=UnitOfDataRate.BITS_PER_SECOND,
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:upload-network",
    ),
    PortSensorDescription(
        "rx_bytes",
        "RX Bytes",
        lambda _e, p: p.get("rx") or 0,
        unit="B",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:download",
        enabled_default=False,
    ),
    PortSensorDescription(
        "tx_bytes",
        "TX Bytes",
        lambda _e, p: p.get("tx") or 0,
        unit="B",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:upload",
        enabled_default=False,
    ),
    PortSensorDescription(
        "in_errors",
        "RX Errors",
        lambda _e, p: p.get("in_errors") or 0,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:alert-circle-outline",
        enabled_default=False,
    ),
    PortSensorDescription(
        "out_errors",
        "TX Errors",
        lambda _e, p: p.get("out_errors") or 0,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:alert-circle-outline",
        enabled_default=False,
    ),
    PortSensorDescription(
        "in_discards",
        "RX Discards",
        lambda _e, p: p.get("in_discards") or 0,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:trash-can-outline",
        enabled_default=False,
    ),
    PortSensorDescription(
        "out_discards",
        "TX Discards",
        lambda _e, p: p.get("out_discards") or 0,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:trash-can-outline",
        enabled_default=False,
    ),
    PortSensorDescription(
        "admin_status",
        "Admin Status",
        _admin_status_value,
        icon="mdi:toggle-switch",
        enabled_default=False,
    ),
    PortSensorDescription(
        "last_change",
        "Last Change",
        lambda _e, p: p.get("last_change"),
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-outline",
        enabled_default=False,
    ),
    PortSensorDescription(
        "port_name",
        "Port Name",
        lambda _e, p: p.get("name"),
        icon="mdi:tag-outline",
    ),
    PortSensorDescription(
        "port_custom",
        "Custom",
        lambda _e, p: p.get("port_custom"),
        icon="mdi:text-box-search",
        enabled_default=False,
    ),
    PortSensorDescription(
        "vlan_id",
        "VLAN",
        lambda _e, p: p.get("vlan"),
        icon="mdi:lan-pending",
        vlan_only=True,
        enabled_default=False,
    ),
    PortSensorDescription(
        "poe_power",
        "PoE Power",
        _poe_power_watts,
        unit="W",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:lightning-bolt",
        poe_only=True,
        suggested_display_precision=1,
    ),
    PortSensorDescription(
        "poe_class",
        "PoE Class",
        lambda _e, p: p.get("poe_class"),
        icon="mdi:flash-outline",
        poe_only=True,
        enabled_default=False,
    ),
    PortSensorDescription(
        "poe_enabled",
        "PoE Status",
        lambda _e, p: "on" if p.get("poe_status") == 3 else "off",
        icon="mdi:power-plug",
        poe_only=True,
        enabled_default=False,
    ),
)


class PortAttributeSensor(SwitchPortPerPortBaseEntity):
    """Generic per-attribute sensor on a port sub-device."""

    def __init__(
        self,
        coordinator: SwitchPortCoordinator,
        entry_id: str,
        port: int,
        description: PortSensorDescription,
        enabled_default: bool | None = None,
    ) -> None:
        super().__init__(coordinator, entry_id, port)
        self._description = description
        self._attr_name = description.name
        self._attr_unique_id = (
            f"{entry_id}_{coordinator.host}_port_{port}_{description.key}"
        )
        self._attr_native_unit_of_measurement = description.unit
        self._attr_device_class = description.device_class
        self._attr_state_class = description.state_class
        self._attr_icon = description.icon
        # ``enabled_default`` lets the config option override the built-in
        # default; None means fall back to the description's own default.
        self._attr_entity_registry_enabled_default = (
            description.enabled_default if enabled_default is None else enabled_default
        )
        self._attr_suggested_display_precision = description.suggested_display_precision

    @property
    def native_value(self) -> Any:
        p = self._port_data()
        if not p:
            return None
        try:
            return self._description.value_fn(self, p)
        except ValueError, TypeError, KeyError, AttributeError, IndexError:
            _LOGGER.debug(
                "value_fn failed for port %s/%s",
                self.port,
                self._description.key,
                exc_info=True,
            )
            return None


# --- System Sensors ---


class SystemCpuSensor(SwitchPortBaseEntity):
    """CPU usage sensor."""

    _attr_name = "CPU Usage"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = None
    _attr_icon = "mdi:cpu-64-bit"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id_suffix = "system_cpu"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return 0
        try:
            return float(self.coordinator.data.system.get("cpu") or 0)
        except ValueError, TypeError:
            return 0


class CustomValueSensor(SwitchPortBaseEntity):
    _attr_name = "Custom Value"
    _attr_icon = "mdi:text-box-search"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_custom_value"

    @property
    def native_value(self) -> Any:
        """Return the custom OID value safely."""
        if not self.coordinator.data:
            return ""
        try:
            return self.coordinator.data.system.get("custom")
        except ValueError, TypeError:
            return ""


class SystemMemorySensor(SwitchPortBaseEntity):
    """Memory usage sensor."""

    _attr_name = "Memory Usage"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = None
    _attr_icon = "mdi:memory"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id_suffix = "system_memory"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return 0
        try:
            return float(self.coordinator.data.system.get("memory") or 0)
        except ValueError, TypeError:
            return 0


class SystemUptimeSensor(SwitchPortBaseEntity):
    """System Uptime sensor.

    Disabled by default: its value advances every poll, which spams the
    recorder. Use ``SystemStartTimeSensor`` ("Online Since") for a stable
    timestamp that only changes on a real reboot.
    """

    _attr_name = "Uptime"
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id_suffix = "system_uptime"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> int | None:
        """Return the state of the sensor (in seconds)."""
        if not self.coordinator.data:
            return 0
        try:
            # Uptime OID typically returns hundredths of a second. Convert to seconds.
            uptime_hsec = int(self.coordinator.data.system.get("uptime") or 0)
            return int(uptime_hsec / 100)
        except ValueError, TypeError:
            return 0


class SystemStartTimeSensor(SwitchPortBaseEntity):
    """Switch boot time — stable timestamp that only moves on a real reboot."""

    _attr_name = "Online Since"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-start"
    _attr_unique_id_suffix = "system_start_time"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.system.get("boot_time")


class SystemHostnameSensor(SwitchPortBaseEntity):
    """System Hostname sensor (for device name info)."""

    _attr_name = "Hostname"
    _attr_icon = "mdi:dns"
    _attr_unique_id_suffix = "system_hostname"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> str | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return ""
        try:
            return self.coordinator.data.system.get("hostname")
        except ValueError, TypeError:
            return ""


class TemperatureSensor(SwitchPortBaseEntity):
    """Switch temperature from ENTITY-SENSOR-MIB (RFC 3433), entPhySensorType=8 (celsius)."""

    _attr_name = "Temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_temperature"

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.system.get("temperature_celsius")


class FanStatusSensor(SwitchPortBaseEntity):
    """Aggregate fan status from ENTITY-SENSOR-MIB (RFC 3433), entPhySensorType=1/10.

    State: "ok" (all fans ok), "degraded" (some not ok), "unavailable" (none reporting ok).
    Per-fan detail exposed as attributes.
    """

    _attr_name = "Fan Status"
    _attr_icon = "mdi:fan"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_fan_status"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        fans = self.coordinator.data.system.get("fans", [])
        if not fans:
            return None
        if all(f["oper_status"] == 1 for f in fans):
            return "ok"
        if any(f["oper_status"] == 1 for f in fans):
            return "degraded"
        return "unavailable"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        fans = self.coordinator.data.system.get("fans", [])
        return {f["name"]: "ok" if f["ok"] else "unavailable" for f in fans}


# =============================================================================
# Setup
# =============================================================================
async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the platform from config_entry. vlans override always to true"""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    # Create entities
    entities: list[SensorEntity] = [
        BandwidthSensor(coordinator, entry.entry_id),
        TotalPoESensor(coordinator, entry.entry_id),
        PoEBudgetTotalSensor(coordinator, entry.entry_id),
        SystemCpuSensor(coordinator, entry.entry_id),
        CustomValueSensor(coordinator, entry.entry_id),
        FirmwareSensor(coordinator, entry.entry_id),
        SystemMemorySensor(coordinator, entry.entry_id),
        SystemUptimeSensor(coordinator, entry.entry_id),
        SystemStartTimeSensor(coordinator, entry.entry_id),
        SystemHostnameSensor(coordinator, entry.entry_id),
        TemperatureSensor(coordinator, entry.entry_id),
        FanStatusSensor(coordinator, entry.entry_id),
    ]

    # Per-port sensors: each port becomes its own sub-device (via_device → switch),
    # with the Status entity as anchor (carries legacy attributes used by the card)
    # plus individual sensors for rates, errors, PoE, VLAN, etc.
    manufacturer = (getattr(coordinator, "manufacturer", "") or "").lower()
    is_hp_like = any(m in manufacturer for m in HP_MANUFACTURER_KEYWORDS)
    # Coordinator may have polled PoE data on first refresh even without manual OIDs
    # (HP/Aruba auto-detection). Detect by scanning current per-port readings.
    has_poe_data = False
    if coordinator.data:
        for pdata in coordinator.data.ports.values():
            if (pdata.get("poe_power") or 0) > 0 or (pdata.get("poe_status") or 0) > 0:
                has_poe_data = True
                break
    poe_available = bool(
        coordinator.base_oids.get("poe_power")
        or coordinator.base_oids.get("poe_status")
        or is_hp_like
        or has_poe_data
    )
    include_vlans = bool(coordinator.include_vlans)
    # Optional per-install override of which per-port sensors are enabled by
    # default. Absent => keep each sensor's built-in default (override=None).
    configured = entry.options.get(CONF_DEFAULT_ENABLED_SENSORS)
    enabled_keys = set(configured) if configured is not None else None
    for port in coordinator.ports:
        entities.append(PortStatusSensor(coordinator, entry.entry_id, port))
        entities.append(PortInfoSensor(coordinator, entry.entry_id, port))
        for desc in PORT_SENSOR_DESCRIPTIONS:
            if desc.poe_only and not poe_available:
                continue
            if desc.vlan_only and not include_vlans:
                continue
            override = None if enabled_keys is None else desc.key in enabled_keys
            entities.append(
                PortAttributeSensor(coordinator, entry.entry_id, port, desc, override)
            )

    async_add_entities(entities)
