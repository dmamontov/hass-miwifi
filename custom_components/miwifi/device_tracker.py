"""Device tracker component."""

from __future__ import annotations

import inspect

import asyncio
import time
from collections import Counter
from functools import cached_property
from typing import Any, Final

from homeassistant.components.device_tracker import ENTITY_ID_FORMAT
try:
    from homeassistant.components.device_tracker import ScannerEntity
except ImportError:  # Home Assistant before the public re-export (2026.6).
    from homeassistant.components.device_tracker.config_entry import ScannerEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_NOT_HOME, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import (
    AddEntitiesCallback,
    EntityPlatform,
    async_get_current_platform,
)
from homeassistant.helpers.restore_state import (
    RestoreEntity,
    async_get as async_get_restore_state,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    ATTRIBUTION,
    ATTR_STATE,
    ATTR_TRACKER_CONNECTION,
    ATTR_TRACKER_DOWN_SPEED,
    ATTR_TRACKER_ENTRY_ID,
    ATTR_TRACKER_FIRST_SEEN,
    ATTR_TRACKER_INTERNET_BLOCKED,
    ATTR_TRACKER_IP,
    ATTR_TRACKER_IS_RESTORED,
    ATTR_TRACKER_LAST_ACTIVITY,
    ATTR_TRACKER_MAC,
    ATTR_TRACKER_NAME,
    ATTR_TRACKER_ONLINE,
    ATTR_TRACKER_OPTIONAL_MAC,
    ATTR_TRACKER_ROUTER_MAC_ADDRESS,
    ATTR_TRACKER_SCANNER,
    ATTR_TRACKER_SIGNAL,
    ATTR_TRACKER_SIGNAL_QUALITY,
    ATTR_TRACKER_TOTAL_USAGE,
    ATTR_TRACKER_UP_SPEED,
    ATTR_TRACKER_UPDATER_ENTRY_ID,
    CONF_IS_TRACK_DEVICES,
    CONF_STAY_ONLINE,
    DEFAULT_CALL_DELAY,
    DEFAULT_STAY_ONLINE,
    DOMAIN,
    SIGNAL_NEW_DEVICE,
    SIGNAL_PURGE_DEVICE,
    UPDATER,
    CONF_ENABLE_PORT_PROBE,
    DEFAULT_ENABLE_PORT_PROBE,
    ATTR_DEVICE_MAC_ADDRESS,
    ATTR_DEVICE_NAME,
    ATTR_DEVICE_MANUFACTURER,
    ATTR_DEVICE_MODEL,
)

from .enum import Connection, DeviceClass
from .helper import (
    async_remove_empty_client_device,
    async_get_serving_node,
    detect_manufacturer,
    device_config_entry_ids,
    device_registry_rows,
    get_config_value,
    LastActivityReader,
    map_signal_quality,
    pretty_size,
)
from .logger import _LOGGER
from .update import MiWiFiNewDeviceNotifier

# From core 2026.9 a device belongs to one config entry and moving it is a single
# `new_config_entry_id`. The add/remove pair it replaces still works there, but is
# deprecated and becomes an error in 2027.8 - and older cores have nothing else.
_MOVES_WITH_NEW_CONFIG_ENTRY_ID: Final = (
    "new_config_entry_id"
    in inspect.signature(dr.DeviceRegistry.async_update_device).parameters
)

# `via_device` names the parent by identifier, which stopped being unique when a
# device became the property of one config entry; 2026.9 takes the parent's row
# id instead and drops the tuple in 2027.8.
_LINKS_BY_VIA_DEVICE_ID: Final = (
    "via_device_id"
    in inspect.signature(dr.DeviceRegistry.async_get_or_create).parameters
)
from .updater import LuciUpdater, async_get_updater, async_get_integrations

def _ensure_via_device_exists(hass: HomeAssistant, via_router_mac: Any):
    """Return the node's device row, creating it if we can, else None.

    - Avoids HA 2025.12+ break by never referencing a non-existing parent.
    - Creates the router device entry (minimal) if we can map MAC -> config_entry_id.
    - Safely ignores non-dict values inside hass.data[DOMAIN].

    The row itself, rather than its identifier, because that is what a recent
    core wants: see `_via_device_info`.
    """

    def _norm_mac(val: Any) -> str:
        """Normalize MAC values (also handles tuple/list/set)."""
        if val is None:
            return ""
        if isinstance(val, (tuple, list, set)):
            try:
                val = next(iter(val))
            except StopIteration:
                return ""
        return str(val).strip().lower()

    via_router_mac_lc = _norm_mac(via_router_mac)
    if not via_router_mac_lc or via_router_mac_lc in ("none", "null"):
        return None

    dev_reg = dr.async_get(hass)

    # The MAC a main lists a node under comes first: a node that was once
    # tracked as a client can have left a client row under that very MAC, and
    # the lookup below would hand that row back as the parent.
    for entry_id, entry_data in (hass.data.get(DOMAIN) or {}).items():
        up = entry_data.get(UPDATER) if isinstance(entry_data, dict) else None
        if _norm_mac(getattr(up, "backhaul_mac", None)) != via_router_mac_lc:
            continue
        own = _norm_mac((getattr(up, "data", None) or {}).get(ATTR_DEVICE_MAC_ADDRESS))
        if not own:
            continue
        for row in device_registry_rows(dev_reg, identifiers={(DOMAIN, own)}):
            if entry_id in device_config_entry_ids(row):
                return row

    # If already exists, ok.
    if rows := device_registry_rows(dev_reg, identifiers={(DOMAIN, via_router_mac_lc)}):
        return rows[0]
    # Map router-mac -> config_entry_id using hass.data[DOMAIN][entry_id][UPDATER]
    domain_data = hass.data.get(DOMAIN, {})
    if not isinstance(domain_data, dict):
        return None

    # A node can advertise its backhaul MAC while its registered identifier
    # uses the hardware MAC. Resolve a known connection alias only on the
    # registered router row owned by that loaded updater.
    alias_rows = device_registry_rows(
        dev_reg, connections={(dr.CONNECTION_NETWORK_MAC, via_router_mac_lc)}
    )

    target_entry_id: str | None = None
    target_name: str | None = None
    target_manufacturer: str | None = None
    target_model: str | None = None

    for entry_id, entry_data in domain_data.items():
        # IMPORTANT: hass.data[DOMAIN] may include non-dict values (bool, etc.)
        if not isinstance(entry_data, dict):
            continue

        up = entry_data.get(UPDATER)
        if not up or not hasattr(up, "data"):
            continue

        udata = getattr(up, "data", {}) or {}

        router_mac = _norm_mac(
            udata.get(ATTR_DEVICE_MAC_ADDRESS) or udata.get("device_mac")
        )
        if router_mac:
            for row in alias_rows:
                if (
                    entry_id in device_config_entry_ids(row)
                    and (DOMAIN, router_mac) in row.identifiers
                ):
                    return row
        if router_mac and router_mac == via_router_mac_lc:
            target_entry_id = entry_id
            target_name = (
                udata.get(ATTR_DEVICE_NAME)
                or udata.get(ATTR_DEVICE_MODEL)
                or "MiWiFi Router"
            )
            target_manufacturer = udata.get(ATTR_DEVICE_MANUFACTURER) or "Xiaomi"
            target_model = udata.get(ATTR_DEVICE_MODEL)
            break

    # If we cannot map it to a known router updater, do NOT set via_device.
    if not target_entry_id:
        return None

    # Create minimal router device so HA can reference the parent safely
    return dev_reg.async_get_or_create(
        config_entry_id=target_entry_id,
        identifiers={(DOMAIN, via_router_mac_lc)},
        connections={(dr.CONNECTION_NETWORK_MAC, via_router_mac_lc)},
        name=target_name,
        manufacturer=target_manufacturer,
        model=target_model,
    )

def _via_device_info(node: Any) -> dict:
    """The DeviceInfo key that hangs a client off the node serving it.

    Which key that is depends on the core: `via_device_id` from 2026.9, the
    `via_device` identifier tuple before it. Nothing at all when we could not
    resolve the node - pointing at a device that does not exist is the 2025.12
    breakage this whole path exists to avoid.

    :param node: the node's device row, or None
    :return dict: zero or one DeviceInfo key
    """

    if node is None:
        return {}

    if _LINKS_BY_VIA_DEVICE_ID:
        return {"via_device_id": node.id}

    return {"via_device": next(iter(node.identifiers), None)}
def _move_device_row(
    dev_reg: dr.DeviceRegistry, row: Any, entry_id: str, stale_links: set[str]
) -> None:
    """Put a device row under the config entry that serves it now.

    A device belongs to one config entry, so from core 2026.9 this is one call:
    `new_config_entry_id`. Before that it took an add followed by a remove, and
    the two together are what that core still recognises as a move rather than a
    deletion - it is deprecated (an error from 2027.8) but it is all an older
    core understands.

    :param dev_reg: dr.DeviceRegistry
    :param row: the row to move
    :param entry_id: str: the entry of the node serving the client
    :param stale_links: set[str]: our own entries still on the row
    """

    if _MOVES_WITH_NEW_CONFIG_ENTRY_ID:
        dev_reg.async_update_device(row.id, new_config_entry_id=entry_id)
        return

    if entry_id not in device_config_entry_ids(row):
        dev_reg.async_update_device(row.id, add_config_entry_id=entry_id)

    for old_entry_id in stale_links:
        dev_reg.async_update_device(row.id, remove_config_entry_id=old_entry_id)


def _reparent_client_device(
    hass: HomeAssistant, mac_lc: str, entry_id: str, via_router_mac: str | None = None
) -> bool:
    """Hand a client over to the node that is serving it now.

    A client keeps one entity for the whole mesh - identity is the MAC, by
    design - but the registry records a device row per config entry that ever
    published it, and nothing takes those rows away again. A client therefore
    collected a row per node it had ever been seen on, so no entry's device list
    answered "the clients on this node": on the mesh this was traced on, one
    phone sat under two nodes at once, having roamed between them.

    The registry must keep the tracker and its sensors together when a client
    changes nodes:

    1. move every MiWiFi entity to the row carrying the tracker and the new entry;
    2. remove rows left empty under our other entries;
    3. move the kept row to the serving entry and update its parent link.

    The entity registry deletes an entity when its device row changes config
    entry while that entity still points at the old one (`async_device_modified`,
    core 2026.9). Update all our entities before moving the row, preserving
    their entity IDs and history.

    A row is removed only after it is empty. Rows carrying entities owned by
    another integration are left alone.

    :param hass: HomeAssistant
    :param mac_lc: str: client MAC, lower case
    :param entry_id: str: the entry of the node serving it now
    :param via_router_mac: str | None: MAC of the node serving the client
    :return bool: True when something was actually moved or dropped
    """

    dev_reg = dr.async_get(hass)

    rows: list = device_registry_rows(dev_reg, identifiers={(DOMAIN, mac_lc)})
    if not rows:
        return False

    # Only ever touch our own entries. The same physical device can legitimately
    # be held by another integration, and that row is none of our business.
    ours: set[str] = {
        entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN)
    }

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "device_tracker", DOMAIN, f"{DOMAIN}-{mac_lc}"
    )
    entity_entry = registry.async_get(entity_id) if entity_id else None

    # The row holding the tracker is the one to keep: move any other and the
    # entity stays behind, on a row about to be emptied or dropped.
    keep = None
    if entity_entry is not None and entity_entry.device_id:
        keep = next((row for row in rows if row.id == entity_entry.device_id), None)
    if keep is None:
        keep = next((row for row in rows if entry_id in device_config_entry_ids(row)), rows[0])

    # Entity.device_info is only applied when an entity is added. Roaming also
    # needs to update the existing device row's "Connected via" link.
    via_node = _ensure_via_device_exists(hass, via_router_mac)
    via_id = via_node.id if via_node is not None else None
    via_changed = (
        via_id is not None
        and via_id != keep.id
        and getattr(keep, "via_device_id", None) != via_id
    )

    keep_entries = device_config_entry_ids(keep)
    row_moved: bool = entry_id not in keep_entries
    # A core before 2026.9 could put several entries on one row, so the row we
    # keep may itself still carry an old node - with or without a move.
    stale_links: set[str] = (keep_entries & ours) - {entry_id}
    # Sensors and the tracker share the client's identity. Since 2026.9 Core
    # may split that identity into one row per entry. Move every MiWiFi entity
    # onto the row we keep *before* changing its owner: otherwise Core deletes
    # sensors still tied to the old entry when the device row changes owner.
    to_relink = [
        entity
        for row in rows
        for entity in er.async_entries_for_device(
            registry, row.id, include_disabled_entities=True
        )
        if entity.platform == DOMAIN
        and entity.config_entry_id in ours
        and (entity.config_entry_id != entry_id or entity.device_id != keep.id)
    ]
    prunable_rows = [
        row
        for row in rows
        if row.id != keep.id
        and device_config_entry_ids(row)
        and device_config_entry_ids(row) <= ours
        and all(
            entity.platform == DOMAIN and entity.config_entry_id in ours
            for entity in er.async_entries_for_device(
                registry, row.id, include_disabled_entities=True
            )
        )
    ]

    if not (
        to_relink or row_moved or stale_links or prunable_rows or via_changed
    ):
        return False

    for entity in to_relink:
        registry.async_update_entity(
            entity.entity_id, config_entry_id=entry_id, device_id=keep.id
        )

    # Remove now-empty rows before moving keep to the target entry, since an
    # existing target row with the same MAC would otherwise collide with it.
    dropped = 0
    for row in prunable_rows:
        if not er.async_entries_for_device(
            registry, row.id, include_disabled_entities=True
        ):
            dev_reg.async_remove_device(row.id)
            dropped += 1

    if row_moved or stale_links:
        _move_device_row(dev_reg, keep, entry_id, stale_links)

    if via_changed:
        dev_reg.async_update_device(keep.id, via_device_id=via_id)

    _LOGGER.debug(
        "[MiWiFi] Client ownership updated; dropped %s empty device row(s)",
        dropped,
    )

    return True


SOURCE_TYPE_ROUTER = "router"

PARALLEL_UPDATES = 0

ATTR_CHANGES: Final = (
    ATTR_TRACKER_IP,
    ATTR_TRACKER_ONLINE,
    ATTR_TRACKER_CONNECTION,
    ATTR_TRACKER_ROUTER_MAC_ADDRESS,
    ATTR_TRACKER_SIGNAL,
    ATTR_TRACKER_DOWN_SPEED,
    ATTR_TRACKER_UP_SPEED,
    ATTR_TRACKER_OPTIONAL_MAC,
    ATTR_TRACKER_INTERNET_BLOCKED,
    "wifi_protocol", "link_tx_rate", "link_rx_rate", "signal_unit", "signal_source",
)

CONFIGURATION_PORTS: Final = [80, 443]

# However slowly the mesh polls or sets up, a restored client that was home is
# held at most this long (seconds) from when its tracker was added.
RESTORED_HOLD_MAX: Final = 300


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up MiWiFi device tracker entry."""

    updater: LuciUpdater = async_get_updater(hass, config_entry.entry_id)

    # ------------------------------------------------------------------
    # Migration / cleanup (entity registry)
    #
    # Goal: one entity per client MAC across the entire mesh.
    # - Legacy scheme created entities per entry_id:  "miwifi-<entry_id>-<mac>-..."
    # - New scheme is stable per MAC:               "miwifi-<mac>"
    #
    # We keep changes minimal and only touch miwifi device_tracker entries.
    # ------------------------------------------------------------------
    registry = er.async_get(hass)

    # 1) Remove legacy per-entry unique IDs for THIS entry.
    legacy_prefix = f"{DOMAIN}-{config_entry.entry_id}-"
    for ent in list(registry.entities.values()):
        if ent.domain != "device_tracker" or ent.platform != DOMAIN:
            continue
        uid = ent.unique_id or ""
        if uid.startswith(legacy_prefix):
            _LOGGER.debug(
                "[MiWiFi] Removing legacy device_tracker entity: %s (uid=%s)",
                ent.entity_id,
                uid,
            )
            registry.async_remove(ent.entity_id)

    # 2) If multiple entities share the same stable unique_id, keep a single one.
    by_uid: dict[str, list[str]] = {}
    for ent in list(registry.entities.values()):
        if ent.domain != "device_tracker" or ent.platform != DOMAIN:
            continue
        uid = ent.unique_id or ""
        if uid.startswith(f"{DOMAIN}-") and ":" in uid:
            by_uid.setdefault(uid, []).append(ent.entity_id)

    for uid, ent_ids in by_uid.items():
        if len(ent_ids) <= 1:
            continue

        def _rank(eid: str) -> tuple[int, str]:
            # Prefer IDs without numeric suffix ("..._2", "..._3", ...)
            tail = eid.rsplit("_", 1)[-1]
            return (1, eid) if tail.isdigit() else (0, eid)

        keep = sorted(ent_ids, key=_rank)[0]
        for eid in ent_ids:
            if eid == keep:
                continue
            _LOGGER.debug(
                "[MiWiFi] Removing duplicate device_tracker entity: %s (uid=%s)",
                eid,
                uid,
            )
            registry.async_remove(eid)

    @callback
    def add_device(new_device: dict) -> None:
        """Add or update a device_tracker entity.

        IMPORTANT:
        - Entity identity must be stable per device (MAC), not per router.
        - In mesh setups, the same client can appear on multiple routers.
          We therefore create ONE entity per MAC and ignore further creations.
        - FIX: If the entity already exists in the entity registry (restored),
          we MUST instantiate it again on startup, otherwise it stays unavailable.
        """

        if (
            not get_config_value(config_entry, CONF_IS_TRACK_DEVICES, True)
            or new_device.get(ATTR_TRACKER_UPDATER_ENTRY_ID) != config_entry.entry_id
        ):
            return  # pragma: no cover

        mac = new_device.get(ATTR_TRACKER_MAC)
        if not mac:
            _LOGGER.warning("Device without MAC found: %s", new_device)
            return

        mac_lc = str(mac).strip().lower()
        mac_norm = mac_lc.replace(":", "_")

        unique_id = f"{DOMAIN}-{mac_lc}"

        # Use global map of live entities (cross-entry safe)
        hass.data.setdefault(DOMAIN, {})
        hass.data[DOMAIN].setdefault("device_tracker_entities", {})
        hass.data[DOMAIN].setdefault("device_tracker_creating", set())

        ent_map = hass.data[DOMAIN]["device_tracker_entities"]
        creating = hass.data[DOMAIN]["device_tracker_creating"]
        
        # --- Global devices cache (mesh-wide) ---
        hass.data.setdefault(DOMAIN, {})
        hass.data[DOMAIN].setdefault("devices_cache", {})
        mac_u = str(mac).strip().upper()
        hass.data[DOMAIN]["devices_cache"][mac_u] = dict(new_device)
        # ---------------------------------------


        # If live instance exists, update it and exit
        ent = ent_map.get(unique_id)
        if ent is not None:
            ent.update_from_router(new_device)
            return

        # Avoid parallel duplicate creations across mesh nodes
        if unique_id in creating:
            return
        creating.add(unique_id)

        try:
            # If entity exists in registry, use that entity_id to re-instantiate after reboot
            existing_entity_id = registry.async_get_entity_id(
                "device_tracker", DOMAIN, unique_id
            )
            entity_id = existing_entity_id or f"device_tracker.miwifi_{mac_norm}"

            async_add_entities(
                [
                    MiWifiDeviceTracker(
                        unique_id,
                        entity_id,
                        new_device,
                        updater,
                        get_config_value(
                            config_entry, CONF_STAY_ONLINE, DEFAULT_STAY_ONLINE
                        ),
                        enable_port_probe=get_config_value(
                            config_entry, CONF_ENABLE_PORT_PROBE, DEFAULT_ENABLE_PORT_PROBE
                        ),
                    )
                ]
            )

        finally:
            creating.discard(unique_id)

        # A client restored from a store is known: not a new device.
        if new_device.get(ATTR_TRACKER_IS_RESTORED):
            return

        # New-device notifier (kept as you had it)
        hass.data[DOMAIN].setdefault("notified_macs_store", {})

        notified_store = hass.data[DOMAIN]["notified_macs_store"]
        router_ip = updater.ip.replace(".", "_")
        if router_ip not in notified_store:
            from homeassistant.helpers.storage import Store

            notified_store[router_ip] = Store(
                hass, 1, f"{DOMAIN}/{router_ip}_notified_macs.json"
            )

        async def _notify() -> None:
            notifier = MiWiFiNewDeviceNotifier(hass)
            await notifier.async_notify_new_device(
                router_ip, mac, new_device, notified_store
            )

        hass.async_create_task(_notify())


    # Initial fill
    for device in updater.devices.values():
        add_device(device)

    # Dispatcher hook
    _unsub_new_device = async_dispatcher_connect(hass, SIGNAL_NEW_DEVICE, add_device)
    _prev_unsub = getattr(updater, "new_device_callback", None)

    if _prev_unsub:

        def _unsub_all() -> None:
            try:
                _prev_unsub()
            finally:
                _unsub_new_device()

        updater.new_device_callback = _unsub_all
    else:
        updater.new_device_callback = _unsub_new_device

    @callback
    def _handle_purge(entry_id: str, mac: str) -> None:
        """Remove a device_tracker entity (and orphan device) safely."""

        if entry_id != config_entry.entry_id:
            return

        mac_lc = str(mac).strip().lower()
        uid_new = f"{DOMAIN}-{mac_lc}"
        uid_legacy = f"{DOMAIN}-{entry_id}-{mac}"

        registry = er.async_get(hass)

        # Remove current entity
        ent_id = registry.async_get_entity_id("device_tracker", DOMAIN, uid_new)
        if ent_id:
            entity_entry = registry.async_get(ent_id)
            device_id = entity_entry.device_id if entity_entry else None
            registry.async_remove(ent_id)
        else:
            device_id = None

        # Remove any remaining legacy entity for same MAC (defensive)
        ent_legacy = registry.async_get_entity_id("device_tracker", DOMAIN, uid_legacy)
        if ent_legacy:
            legacy_entry = registry.async_get(ent_legacy)
            device_id = device_id or (legacy_entry.device_id if legacy_entry else None)
            registry.async_remove(ent_legacy)

        async_remove_empty_client_device(hass, device_id)

    async_dispatcher_connect(hass, SIGNAL_PURGE_DEVICE, _handle_purge)

class MiWifiDeviceTracker(ScannerEntity, CoordinatorEntity, RestoreEntity):
    """MiWifi device tracker entry."""

    _attr_attribution: str = ATTRIBUTION
    _attr_device_class: str = DeviceClass.DEVICE_TRACKER

    _configuration_port: int | None = None
    _is_connected: bool = False
    # Until a router reports a restored client that was home when Home
    # Assistant stopped: when its tracker was added.
    _restored_at: int | None = None

    def __init__(
        self,
        unique_id: str,
        entity_id: str,
        device: dict,
        updater: LuciUpdater,
        stay_online: int,
        enable_port_probe: bool = False,
    ) -> None:
        """Initialize the tracker."""

        # Be explicit to avoid MRO surprises with ScannerEntity + CoordinatorEntity
        CoordinatorEntity.__init__(self, coordinator=updater)

        self._device = dict(device)
        self._updater = updater
        self._stay_online = max(int(stay_online or 0), 10)
        self._last_activity = LastActivityReader()

        self.entity_id = entity_id
        self._attr_unique_id = unique_id

        # FIX: this MUST exist (HA reads device_info during add)
        self._attr_name = self._device.get(ATTR_TRACKER_NAME, self.mac_address)

        # Initial availability/connection
        self._attr_available = updater.data.get(ATTR_STATE, False)
        if self._attr_available:
            self._is_connected = not self._device.get(ATTR_TRACKER_IS_RESTORED, False)

        # Port probing optional
        self._enable_port_probe = enable_port_probe
        self._ports_checked: bool = False

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        await CoordinatorEntity.async_added_to_hass(self)

        # A restored client has not been reported since the start, and its node
        # may not list it before this tracker exists: on a full restart a node
        # can poll before any topology graph is there, and a wired client comes
        # only with the main's push. One that was home when Home Assistant
        # stopped stays home until the mesh has had the chance to report it (see
        # _last_seen), or a present client would show a departure and an
        # arrival. Not while its node is unreachable: the hold would only show
        # a client that left arriving once the node is back.
        if self._device.get(ATTR_TRACKER_IS_RESTORED) and self._attr_available:
            last_state = await self.async_get_last_state()
            if (
                last_state is not None
                and last_state.state
                not in (STATE_NOT_HOME, STATE_UNAVAILABLE, STATE_UNKNOWN)
                and self._last_state_is_current()
            ):
                self._restored_at = int(time.time())
                self._is_connected = True

        # Keep a global map so any router entry can update the live entity
        # without trying to reach entities from another EntityPlatform.
        self.hass.data.setdefault(DOMAIN, {})
        self.hass.data[DOMAIN].setdefault("device_tracker_entities", {})
        self.hass.data[DOMAIN]["device_tracker_entities"][self.unique_id] = self

        # Adding the entity is what creates this client's device row, under the
        # entry whose platform added it - so a restart leaves the node that held
        # the client before with a row and no entity. Roaming reaches the update
        # branch of `add_device` and is already handled there; a restart never
        # does, which is why the rows survived one.
        entry_id = self._device.get(ATTR_TRACKER_UPDATER_ENTRY_ID)
        if entry_id:
            _reparent_client_device(
                self.hass,
                self.mac_address,
                entry_id,
                self._device.get(ATTR_TRACKER_ROUTER_MAC_ADDRESS),
            )

        if not self._enable_port_probe:
            return

        self.hass.loop.call_later(
            DEFAULT_CALL_DELAY,
            lambda: self.hass.async_create_task(self.check_ports()),
        )

    @callback
    def update_from_router(self, device: dict) -> None:
        """Refresh a live client and its registry ownership after a mesh update."""
        self._device = dict(device)
        entry_id = self._device.get(ATTR_TRACKER_UPDATER_ENTRY_ID)
        if entry_id:
            _reparent_client_device(
                self.hass,
                self.mac_address,
                entry_id,
                self._device.get(ATTR_TRACKER_ROUTER_MAC_ADDRESS),
            )
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Cleanup when entity is removed."""
        try:
            ent_map = self.hass.data.get(DOMAIN, {}).get("device_tracker_entities", {})
            ent_map.pop(self.unique_id, None)
        finally:
            await super().async_will_remove_from_hass()

    @property
    def available(self) -> bool:
        """Is available."""
        return self._attr_available and self.coordinator.last_update_success

    @cached_property
    def mac_address(self) -> str:
        """Return the mac address of the device."""
        mac = self._device.get(ATTR_TRACKER_MAC)
        return str(mac).strip().lower()


    @property
    def manufacturer(self) -> str | None:
        """Return manufacturer of the device."""
        return detect_manufacturer(self.mac_address)

    @property
    def ip_address(self) -> str | None:
        """Return the primary ip address of the device."""
        return self._device.get(ATTR_TRACKER_IP, None)

    @property
    def is_connected(self) -> bool:
        """Return true if the device is connected to the network."""
        return self._is_connected

    @cached_property
    def unique_id(self) -> str:
        """Return unique ID of the entity."""
        return self._attr_unique_id

    @property
    def icon(self) -> str:
        """Return device icon."""
        return "mdi:lan-connect" if self.is_connected else "mdi:lan-disconnect"

    def _speed_attribute(self, key: str) -> str:
        """Format a speed, or leave it empty when the router reports none."""
        speed = self._device.get(key, 0.0)
        if not self.is_connected or speed is None:
            return ""
        return pretty_size(float(speed))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        signal: Any = self._device.get(ATTR_TRACKER_SIGNAL, "")
        connection: Any = self._device.get(ATTR_TRACKER_CONNECTION, None)

        if not self.is_connected or connection == Connection.LAN:
            signal = ""

        if connection is not None and isinstance(connection, Connection):
            connection = connection.phrase  # type: ignore[assignment]

        signal_key = (
            map_signal_quality(int(signal), self._device.get("signal_unit")) if signal not in ("", None) else None
        )

        total_bytes = int(self._device.get(ATTR_TRACKER_TOTAL_USAGE, 0) or 0)
        if self.is_connected and total_bytes > 0:
            mb = total_bytes / (1024 * 1024)
            if mb >= 1024:
                total_usage_str = f"{round(mb / 1024, 2)} GB"
            else:
                total_usage_str = f"{round(mb, 2)} MB"
        else:
            total_usage_str = "0 MB"

        connected_via_router_mac  = self._device.get(ATTR_TRACKER_ROUTER_MAC_ADDRESS, None)
        connected_via_entry_id  = self._device.get(ATTR_TRACKER_UPDATER_ENTRY_ID, None)
        # `router_mac` is the MAC the main names the node by, which on some
        # leaves is not the MAC of the node's own device: name the node too.
        serving_node = async_get_serving_node(self.hass, connected_via_router_mac)

        return {
            ATTR_TRACKER_SCANNER: DOMAIN,
            ATTR_TRACKER_MAC: self.mac_address,
            ATTR_TRACKER_IP: self.ip_address,
            ATTR_TRACKER_ONLINE: self._device.get(ATTR_TRACKER_ONLINE, None)
            if self.is_connected
            else "",
            ATTR_TRACKER_CONNECTION: connection,

            # Mesh: "Connected via ..."
            ATTR_TRACKER_ROUTER_MAC_ADDRESS: connected_via_router_mac,
            ATTR_TRACKER_UPDATER_ENTRY_ID: connected_via_entry_id,

            # Opcional (si el panel ya usa estas keys o quieres compatibilidad)
            "connected_via_router_mac": connected_via_router_mac,
            "connected_via_entry_id": connected_via_entry_id,
            "connected_via_router_device_mac": serving_node[0] if serving_node else None,
            "connected_via_router_name": serving_node[1] if serving_node else None,
            
            ATTR_TRACKER_SIGNAL: signal,
            "signal_unit": self._device.get("signal_unit") if self.is_connected else None,
            "signal_source": self._device.get("signal_source") if self.is_connected else None,
            "wifi_protocol": self._device.get("wifi_protocol") if self.is_connected else None,
            "link_tx_rate": self._device.get("link_tx_rate") if self.is_connected else None,
            "link_rx_rate": self._device.get("link_rx_rate") if self.is_connected else None,
            ATTR_TRACKER_DOWN_SPEED: self._speed_attribute(ATTR_TRACKER_DOWN_SPEED),
            ATTR_TRACKER_UP_SPEED: self._speed_attribute(ATTR_TRACKER_UP_SPEED),
            ATTR_TRACKER_LAST_ACTIVITY: self._device.get(ATTR_TRACKER_LAST_ACTIVITY, None),
            ATTR_TRACKER_SIGNAL_QUALITY: signal_key,
            ATTR_TRACKER_TOTAL_USAGE: total_usage_str,
            ATTR_TRACKER_INTERNET_BLOCKED: self._device.get(
                ATTR_TRACKER_INTERNET_BLOCKED, False
            ),
            ATTR_TRACKER_FIRST_SEEN: self._device.get(ATTR_TRACKER_FIRST_SEEN, None),
        }


    @property
    def configuration_url(self) -> str | None:
        """Configuration url."""
        if self._configuration_port is None:
            return None

        _schema: str = "https" if self._configuration_port == 443 else "http"
        return (
            f"{_schema}://{self.ip_address}"
            if self._configuration_port in [80, 443]
            else f"{_schema}://{self.ip_address}:{self._configuration_port}"
        )

    @property
    def device_info(self) -> DeviceInfo:  # pylint: disable=overridden-final-method
        """Return device info."""
        # If the router/node MAC is known, try to link the client device through it.
        # This enables "Connected via <node>" in the HA UI.
        via_router_mac_lc = str(
            self._device.get(ATTR_TRACKER_ROUTER_MAC_ADDRESS) or ""
        ).strip().lower()
        _optional_mac = self._device.get(ATTR_TRACKER_OPTIONAL_MAC, None)
        connections = {(dr.CONNECTION_NETWORK_MAC, self.mac_address)}
        if _optional_mac is not None:
            connections.add(
                (dr.CONNECTION_NETWORK_MAC, str(_optional_mac).strip().lower())
            )

        node = _ensure_via_device_exists(self.hass, via_router_mac_lc)
        # A stored parent MAC or an alias can resolve to the client's own row.
        # Core rejects that link before adding the tracker; keep the client
        # identity and omit only the invalid parent reference.
        if node is not None and (
            (DOMAIN, self.mac_address) in node.identifiers
            or connections & node.connections
        ):
            node = None
        via_node = _via_device_info(node)

        if _optional_mac is not None:
            return DeviceInfo(
                connections=connections,
                # Identify the device by its own MAC (stable across mesh)
                identifiers={(DOMAIN, self.mac_address)},
                name=self._attr_name,
                manufacturer=self.manufacturer,
                **via_node,
            )

        return DeviceInfo(
            connections=connections,
            identifiers={(DOMAIN, self.mac_address)},
            name=self._attr_name,
            configuration_url=self.configuration_url,
            manufacturer=self.manufacturer,
            **via_node,
        )

    @cached_property
    def source_type(self) -> str:
        """Return source type."""
        return SOURCE_TYPE_ROUTER

    @cached_property
    def entity_registry_enabled_default(self) -> bool:
        """Force enabled."""
        return True


    def _last_state_is_current(self) -> bool:
        """Whether the last state is the one saved at the last save.

        Core keeps the state of an entity that no entry provided in a run - its
        node did not load - for a week, with the time it was saved: that client
        may have left days ago.

        A save gives every live entity the same time, while an entity removed
        since the start - a reload, a purge - gets the time of its removal, a
        time of its own: the last save is the newest time that two states or
        more share, not the newest of all.

        :return bool: the tracker was live when the last states were last saved
        """

        restore_data = async_get_restore_state(self.hass)
        if hasattr(restore_data, "last_states"):
            last_states = restore_data.last_states
            own = last_states.get(self.entity_id)
            stored_states = last_states.values()
        else:
            # HA 2026.11 stores registered and unregistered entities separately.
            # Its lookup also handles entity IDs changed after the last save.
            own = restore_data.async_get_stored_state(self.entity_id)
            stored_states = (
                *restore_data.last_states_by_entity_id.values(),
                *restore_data.last_states_by_entity_registry_id.values(),
            )
        if own is None:
            return False

        saved: Counter = Counter(stored.last_seen for stored in stored_states)
        if not saved:
            return False
        last_save = max(
            (seen for seen, count in saved.items() if count > 1), default=max(saved)
        )

        return own.last_seen >= last_save

    def _last_seen(self, device: dict, last_ts: int) -> int:
        """When the client was last seen, for the stay_online window.

        A restored record was last seen before Home Assistant stopped. As long
        as no router has reported the client again, one that was home then
        counts as seen until every node has polled once more - the longest scan
        interval in the mesh, one request timing out - and while a node has not
        finished its first refresh, setting up or retrying it: it has not
        listed or pushed its clients yet. Never longer than RESTORED_HOLD_MAX.

        :param device: dict: the record the state is computed from
        :param last_ts: int: its last activity, as a timestamp
        :return int: timestamp
        """

        if not device.get(ATTR_TRACKER_IS_RESTORED):
            self._restored_at = None

        if self._restored_at is None:
            return last_ts

        updaters: list = [
            integration[UPDATER]
            for integration in async_get_integrations(self.hass).values()
            if isinstance(integration[UPDATER], LuciUpdater)
        ] or [self._updater]

        seen: int = self._restored_at + max(
            updater._scan_interval + updater.timeout for updater in updaters
        )
        if any(updater._is_first_update for updater in updaters):
            seen = max(seen, int(time.time()))

        return max(last_ts, min(seen, self._restored_at + RESTORED_HOLD_MAX))

    def _handle_coordinator_update(self) -> None:
        """Update state."""
        is_available: bool = self._updater.data.get(ATTR_STATE, False)

        # Updater usually stores MAC keys in upper-case.
        mac_key = self.mac_address.upper()
        device = self._updater.devices.get(mac_key)

        # Fallback: optional MAC (some devices expose a second MAC).
        opt = str(self._device.get(ATTR_TRACKER_OPTIONAL_MAC) or "").strip()
        if device is None and opt:
            device = self._updater.devices.get(opt.upper())

        # Mesh-wide cache (updated by ANY router entry via add_device()).
        cache = self.hass.data.get(DOMAIN, {}).get("devices_cache", {})
        if device is None and isinstance(cache, dict):
            device = cache.get(mac_key)
            if device is None and opt:
                device = cache.get(opt.upper())

        # If device is not present in current refresh, keep last known attributes and
        # compute connectivity based on last_activity + stay_online window.
        if device is None:
            last_ts: int = self._last_seen(
                self._device,
                self._last_activity.read(str(self._device.get(ATTR_TRACKER_LAST_ACTIVITY))),
            )
            is_connected = False
            if last_ts:
                is_connected = (int(time.time()) - last_ts) <= self._stay_online

            if (
                self._attr_available == is_available
                and self._is_connected == is_connected
            ):
                return

            self._attr_available = is_available
            self._is_connected = is_connected
            self.async_write_ha_state()
            return

        # Found device data (either from this updater or mesh-wide cache).
        device = self._update_entry(dict(device))

        # Connectivity: last_activity aging window. If router reports the device but we
        # can't parse a timestamp, treat it as connected.
        current_ts: int = self._last_activity.read(
            str(device.get(ATTR_TRACKER_LAST_ACTIVITY))
        )
        if not current_ts:
            current_ts = self._last_activity.read(
                str(self._device.get(ATTR_TRACKER_LAST_ACTIVITY))
            )
        current_ts = self._last_seen(device, current_ts)

        if current_ts:
            is_connected = (int(time.time()) - current_ts) <= self._stay_online
        else:
            is_connected = True

        attr_changed: list = [
            attr for attr in ATTR_CHANGES if self._device.get(attr) != device.get(attr)
        ]
        if self._device.get(ATTR_TRACKER_LAST_ACTIVITY) != device.get(
            ATTR_TRACKER_LAST_ACTIVITY
        ):
            attr_changed.append(ATTR_TRACKER_LAST_ACTIVITY)

        if (
            self._attr_available == is_available
            and self._is_connected == is_connected
            and not attr_changed
        ):
            return

        self._attr_available = is_available
        self._is_connected = is_connected
        self._device = dict(device)

        # Keep name updated if router reports new name
        self._attr_name = self._device.get(ATTR_TRACKER_NAME, self.mac_address)

        self.async_write_ha_state()

    def _update_entry(self, track_device: dict) -> dict:
        """Update device entry."""
        entry_id: str | None = track_device.get(ATTR_TRACKER_ENTRY_ID)

        device_registry: dr.DeviceRegistry = dr.async_get(self.hass)
        rows: list = device_registry_rows(
            device_registry,
            connections={(dr.CONNECTION_NETWORK_MAC, self.mac_address)},
        )
        device: dr.DeviceEntry | None = rows[0] if rows else None

        # Which node owns this client is decided in one place, and it is
        # _reparent_client_device. What used to stand here added the tracker's
        # entry to the device on every cycle, which is how the links piled up in
        # the first place - and from core 2026.9 an add on its own does nothing
        # at all except warn.
        if device is not None:
            if device.configuration_url is None and self.configuration_url is not None:
                device_registry.async_update_device(device.id, configuration_url=self.configuration_url)

            if device.manufacturer is None and self.manufacturer is not None:
                device_registry.async_update_device(device.id, manufacturer=self.manufacturer)

        if (
            entry_id in self.hass.data.get(DOMAIN, {})
            and self._updater != self.hass.data[DOMAIN][entry_id][UPDATER]
        ):
            self._updater = self.hass.data[DOMAIN][entry_id][UPDATER]
            self._device[ATTR_TRACKER_ENTRY_ID] = entry_id
            mac_key = self.mac_address.upper()
            track_device = self._updater.devices.get(mac_key, track_device)

        return track_device


    async def check_ports(self) -> None:
        """Scan port to configuration URL (async-safe)."""
        if self.ip_address is None:
            return

        for port in CONFIGURATION_PORTS:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.ip_address, port),
                    timeout=3,
                )
                writer.close()
                await writer.wait_closed()
                self._configuration_port = port
                break
            except (asyncio.TimeoutError, ConnectionRefusedError, OSError):
                continue
