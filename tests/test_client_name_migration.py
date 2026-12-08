"""Verify Home Assistant's migration preserves previously customized names."""
import attr
import logging
from dataclasses import replace
from unittest.mock import AsyncMock
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockEntityPlatform

from custom_components.miwifi.const import DOMAIN
from custom_components.miwifi.sensor import MIWIFI_DEVICE_SENSORS, MiWifiDeviceAttributeSensor


async def test_existing_custom_name_survives_core_registry_migration(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"ip_address": "192.0.2.1"})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id,
                 identifiers={(DOMAIN, "synthetic-client")}, name="Test client")
    registry = er.async_get(hass)
    row = registry.async_get_or_create("sensor", DOMAIN, "synthetic-sensor",
          config_entry=entry, device_id=device.id, has_entity_name=True)
    row = registry.async_update_entity(row.entity_id, name="Mi nombre personalizado")
    if hasattr(row, "compat_name"):
        # Run HA's actual 1.23 -> 1.24 migration on an existing user name.
        data = {"entities": [{"name": row.name, "device_id": device.id,
                 "area_id": None, "options": {}, "aliases_v2": [None]}],
                 "deleted_entities": [], "settings": {}}
        store = er.EntityRegistryStore(hass, 1, "synthetic_entity_registry")
        migrated = await store._async_migrate_func(1, 23, data)
        stored = migrated["entities"][0]
        assert stored["name"] == "Mi nombre personalizado"
        assert stored["compat_name"] == "Mi nombre personalizado"
        # Evaluate HA's friendly-name contract on the migrated registry row.
        migrated_row = attr.evolve(row, name=stored["name"], compat_name=stored["compat_name"])
        assert er.async_get_legacy_friendly_name(hass, migrated_row) == "Mi nombre personalizado"
    else:
        assert row.name == "Mi nombre personalizado"
    assert registry.async_get(row.entity_id).name == "Mi nombre personalizado"


async def test_user_name_and_identity_survive_updates_and_platform_reload(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={"ip_address": "192.0.2.1"})
    entry.add_to_hass(hass)
    updater = DataUpdateCoordinator(hass, logging.getLogger(__name__), name="test", config_entry=entry, update_method=AsyncMock(return_value={}))
    updater.data = {}
    device = {"mac": "02:00:00:00:00:41", "name": "Test client", "signal": 25}
    updater.devices = {device["mac"]: device}
    description = replace(next(d for d in MIWIFI_DEVICE_SENSORS if d.key == "signal_quality"), entity_registry_enabled_default=True)

    async def add_sensor():
        platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
        platform.config_entry = entry
        platform.async_prepare()
        sensor = MiWifiDeviceAttributeSensor(updater, device, description)
        await platform.async_add_entities([sensor])
        return platform, sensor

    platform, sensor = await add_sensor()
    registry = er.async_get(hass)
    registry.async_update_entity(sensor.entity_id, name="Mi nombre personalizado")
    await hass.async_block_till_done()
    original_id, unique_id = sensor.entity_id, sensor.unique_id
    original_visible_name = hass.states.get(original_id).attributes["friendly_name"]
    assert "Mi nombre personalizado" in original_visible_name
    updater.async_set_updated_data({"refresh": 1})
    await hass.async_block_till_done()
    assert hass.states.get(original_id).attributes["friendly_name"] == original_visible_name
    await platform.async_reset()
    platform, sensor = await add_sensor()
    assert sensor.entity_id == original_id and sensor.unique_id == unique_id
    assert registry.async_get(original_id).name == "Mi nombre personalizado"
    assert hass.states.get(original_id).attributes["friendly_name"] == original_visible_name
    await platform.async_reset()
