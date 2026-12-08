"""Tests for the miwifi component."""

# pylint: disable=no-member,too-many-statements,protected-access,too-many-lines

from __future__ import annotations

import json
import logging
import urllib.parse
from typing import Final
from unittest.mock import AsyncMock

from homeassistant import setup
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_IP_ADDRESS,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_TIMEOUT,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry, load_fixture, async_fire_time_changed,
)

from custom_components.miwifi.const import (
    CONF_ACTIVITY_DAYS,
    CONF_ENCRYPTION_ALGORITHM,
    CONF_ENABLE_PORT_PROBE,
    CONF_IS_FORCE_LOAD,
    CONF_PROTOCOL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TIMEOUT,
    DOMAIN,
    OPTION_IS_FROM_FLOW,
    SIGNAL_NEW_DEVICE,
    UPDATER,
)
from custom_components.miwifi.enum import EncryptionAlgorithm
from custom_components.miwifi.helper import get_config_value, get_store
from custom_components.miwifi.updater import LuciUpdater

MOCK_IP_ADDRESS: Final = "192.168.31.1"
MOCK_PASSWORD: Final = "**REDACTED**"
OPTIONS_FLOW_DATA: Final = {
    CONF_PROTOCOL: "http",
    CONF_IP_ADDRESS: MOCK_IP_ADDRESS,
    CONF_PASSWORD: MOCK_PASSWORD,
    CONF_TIMEOUT: DEFAULT_TIMEOUT,
    CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
}

_LOGGER = logging.getLogger(__name__)


def device_info_field(info, field):
    """Read DeviceInfo across the mapping and dataclass Core APIs."""
    if hasattr(info, field):
        return getattr(info, field)
    return info[field]


async def async_setup(
    hass: HomeAssistant,
    _ip: str = MOCK_IP_ADDRESS,
    without_store: bool = False,
    activity_days: int = 0,
    is_force: bool = False,
    enable_port_probe: bool = False,
) -> list:
    """Setup.

    :param hass: HomeAssistant
    :param _ip: str
    :param without_store: bool
    :param activity_days: int
    :param is_force: bool
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data=OPTIONS_FLOW_DATA
        | {
            CONF_IP_ADDRESS: _ip,
            CONF_IS_FORCE_LOAD: is_force,
            CONF_ACTIVITY_DAYS: activity_days,
            CONF_ENABLE_PORT_PROBE: enable_port_probe,
        },
        options={OPTION_IS_FROM_FLOW: True},
    )
    config_entry.add_to_hass(hass)

    await setup.async_setup_component(hass, "http", {})

    updater: LuciUpdater = LuciUpdater(
        hass,
        _ip,
        get_config_value(config_entry, CONF_PASSWORD),
        get_config_value(
            config_entry, CONF_ENCRYPTION_ALGORITHM, EncryptionAlgorithm.SHA1
        ),
        get_config_value(config_entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        get_config_value(config_entry, CONF_TIMEOUT, DEFAULT_TIMEOUT),
        get_config_value(config_entry, CONF_IS_FORCE_LOAD, is_force),
        activity_days,
        None if without_store else get_store(hass, _ip),
        entry_id=config_entry.entry_id,
        config_entry=config_entry,
        protocol="http",
    )

    @callback
    def add_device(device: dict) -> None:
        """Add device.

        :param device: dict: Device object
        """

        return

    updater.new_device_callback = async_dispatcher_connect(
        hass, SIGNAL_NEW_DEVICE, add_device
    )

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][config_entry.entry_id] = {
        CONF_IP_ADDRESS: _ip,
        UPDATER: updater,
    }

    return [updater, config_entry]


async def async_mock_luci_client(mock_luci_client) -> None:
    """Mock"""

    mock_luci_client.return_value.diagnostics = {}
    mock_luci_client.return_value.netmode = AsyncMock(return_value={"netmode": 0, "code": 0})
    mock_luci_client.return_value.mac_filter_info = AsyncMock(return_value={"code": 0, "list": []})
    mock_luci_client.return_value.macfilter_info = AsyncMock(return_value={"code": 0, "list": []})
    mock_luci_client.return_value.portforward = AsyncMock(return_value={"code": 0, "list": []})
    mock_luci_client.return_value.logout = AsyncMock(return_value=None)
    mock_luci_client.return_value.login = AsyncMock(
        return_value=json.loads(load_fixture("login_data.json"))
    )
    mock_luci_client.return_value.init_info = AsyncMock(
        return_value=json.loads(load_fixture("init_info_data.json"))
    )
    mock_luci_client.return_value.status = AsyncMock(
        return_value=json.loads(load_fixture("status_data.json"))
    )
    mock_luci_client.return_value.rom_update = AsyncMock(
        return_value=json.loads(load_fixture("rom_update_data.json"))
    )
    mock_luci_client.return_value.mode = AsyncMock(
        return_value=json.loads(load_fixture("mode_data.json"))
    )
    mock_luci_client.return_value.wan_info = AsyncMock(
        return_value=json.loads(load_fixture("wan_info_data.json"))
    )
    mock_luci_client.return_value.led = AsyncMock(
        return_value=json.loads(load_fixture("led_data.json"))
    )
    mock_luci_client.return_value.wifi_connect_devices = AsyncMock(
        return_value=json.loads(load_fixture("wifi_connect_devices_data.json"))
    )
    mock_luci_client.return_value.wifi_detail_all = AsyncMock(
        return_value=json.loads(load_fixture("wifi_detail_all_data.json"))
    )
    mock_luci_client.return_value.wifi_diag_detail_all = AsyncMock(
        return_value=json.loads(load_fixture("wifi_diag_detail_all_data.json"))
    )
    mock_luci_client.return_value.device_list = AsyncMock(
        return_value=json.loads(load_fixture("device_list_data.json"))
    )
    mock_luci_client.return_value.vpn_status = AsyncMock(
        return_value=json.loads(load_fixture("vpn_status_data.json"))
    )

    async def mock_avaliable_channels(index: int = 1) -> dict:
        """Mock channels"""

        if index == 2:
            return json.loads(load_fixture("avaliable_channels_5g_data.json"))

        if index == 3:
            return json.loads(load_fixture("avaliable_channels_5g_game_data.json"))

        return json.loads(load_fixture("avaliable_channels_2g_data.json"))

    mock_luci_client.return_value.avaliable_channels = AsyncMock(
        side_effect=mock_avaliable_channels
    )
    mock_luci_client.return_value.new_status = AsyncMock(
        return_value=json.loads(load_fixture("new_status_data.json"))
    )
    mock_luci_client.return_value.wifi_ap_signal = AsyncMock(
        return_value=json.loads(load_fixture("wifi_ap_signal_data.json"))
    )
    mock_luci_client.return_value.topo_graph = AsyncMock(
        return_value=json.loads(load_fixture("topo_graph_data.json"))
    )


def load_leaf_status() -> dict:
    """Report the node MAC referenced by clients in the parent census.

    The original fixture declares 01:00:00:00:00:00, while the client parent
    and node row declare 00:00:00:00:00:04. These polling scenarios use one
    node MAC; hardware/backhaul alias resolution is tested separately.
    """
    status = json.loads(load_fixture("status_parent_data.json"))
    status["hardware"]["mac"] = "00:00:00:00:00:04"
    return status


def get_url(
    path: str,
    query_params: dict | None = None,
    use_stok: bool = True,
) -> str:
    """Generate url

    :param path: str
    :param query_params: dict | None
    :param use_stok:  bool
    :return: str
    """

    if query_params is not None and len(query_params) > 0:
        path += f"?{urllib.parse.urlencode(query_params, doseq=True)}"

    _stok: str = ";stok=**REDACTED**/" if use_stok else ""

    return f"http://{MOCK_IP_ADDRESS}/cgi-bin/luci/{_stok}api/{path}"


class MultipleSideEffect:  # pylint: disable=too-few-public-methods
    """Multiple side effect"""

    def __init__(self, *fns):
        """init"""

        self.funcs = iter(fns)

    def __call__(self, *args, **kwargs):
        """call"""

        func = next(self.funcs)
        return func(*args, **kwargs)


async def async_first_refresh(updater):
    """Run the first-refresh API within the HA config-entry setup lifecycle."""
    entry = updater.config_entry
    state = entry.state
    entry.mock_state(updater.hass, ConfigEntryState.SETUP_IN_PROGRESS)
    try:
        await updater.async_config_entry_first_refresh()
    finally:
        entry.mock_state(updater.hass, state)


def async_advance_time(hass, freezer, when):
    """Advance the clock as well as firing timers, including deferred reloads."""
    freezer.move_to(when)
    # Both wall time and loop deadlines must advance before callbacks run.
    # Otherwise a callback rearms against the old loop time and fires again
    # immediately after move_to, consuming an extra scripted polling response.
    async_fire_time_changed(hass, when)


def assert_snapshot_contains(actual, expected, path="snapshot"):
    """Check fixture fields without rejecting newly added diagnostic metadata."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path}: expected dict, got {actual!r}"
        for key, value in expected.items():
            assert key in actual, f"Missing fixture field: {path}.{key}"
            assert_snapshot_contains(actual[key], value, f"{path}.{key}")
    else:
        assert actual == expected, f"{path}: {actual!r} != {expected!r}"


def assert_announced_macs(dispatcher, expected: set[str]) -> None:
    """Check discovered clients while allowing recovery of missing trackers.

    These updater tests do not load entity platforms. A known client's tracker
    is therefore still missing on subsequent polls and can be announced again.
    The real-platform recovery tests verify that this creates only one entity.
    """
    deliveries = dispatcher.call_args_list
    assert all(len(call.args) >= 3 and call.args[1] == SIGNAL_NEW_DEVICE for call in deliveries)
    actual = {call.args[2]["mac"] for call in deliveries}
    assert actual == expected, f"Announced clients: {actual!r} != {expected!r}"
