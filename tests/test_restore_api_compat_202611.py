"""Regression for HA 2026.11's two restore-state indexes."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.core import State
from homeassistant.helpers import entity_registry as er, restore_state
from custom_components.miwifi.device_tracker import MiWifiDeviceTracker


def test_registered_and_unregistered_states_share_last_save():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    own = SimpleNamespace(last_seen=now)
    other = SimpleNamespace(last_seen=now)
    removed = SimpleNamespace(last_seen=now + timedelta(minutes=1))
    restored = SimpleNamespace(last_states_by_entity_id={"sensor.unregistered": other},
                               last_states_by_entity_registry_id={"registry-own": own, "registry-removed": removed},
                               async_get_stored_state=lambda entity_id: own if entity_id == "device_tracker.client" else None)
    tracker = SimpleNamespace(hass=object(), entity_id="device_tracker.client")
    with patch("custom_components.miwifi.device_tracker.async_get_restore_state", return_value=restored):
        assert MiWifiDeviceTracker._last_state_is_current(tracker)
        own.last_seen -= timedelta(hours=1)
        assert not MiWifiDeviceTracker._last_state_is_current(tracker)


def test_legacy_index_and_missing_states_keep_existing_behavior():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    own = SimpleNamespace(last_seen=now)
    restored = SimpleNamespace(last_states={"device_tracker.client": own, "sensor.other": SimpleNamespace(last_seen=now)})
    tracker = SimpleNamespace(hass=object(), entity_id="device_tracker.client")
    with patch("custom_components.miwifi.device_tracker.async_get_restore_state", return_value=restored):
        assert MiWifiDeviceTracker._last_state_is_current(tracker)
        restored.last_states.clear()
        assert not MiWifiDeviceTracker._last_state_is_current(tracker)


async def test_disabled_registered_entity_is_read_without_registry_updates(hass):
    registry = er.async_get(hass)
    entity = registry.async_get_or_create("device_tracker", "miwifi", "synthetic-client",
                                          disabled_by=er.RegistryEntryDisabler.USER)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    own = restore_state.StoredState(State(entity.entity_id, "home"), None, now)
    other = restore_state.StoredState(State("sensor.synthetic", "on"), None, now)
    data = restore_state.async_get(hass)
    if hasattr(data, "last_states"):
        data.last_states.update({entity.entity_id: own, "sensor.synthetic": other})
    else:
        data.last_states_by_entity_registry_id[entity.id] = own
        data.last_states_by_entity_id["sensor.synthetic"] = other
    events = []
    unsubscribers = [hass.bus.async_listen(event, events.append) for event in
                     ("entity_registry_updated", "device_registry_updated")]
    tracker = SimpleNamespace(hass=hass, entity_id=entity.entity_id)
    assert MiWifiDeviceTracker._last_state_is_current(tracker)
    await hass.async_block_till_done()
    for unsubscribe in unsubscribers:
        unsubscribe()
    assert not events
