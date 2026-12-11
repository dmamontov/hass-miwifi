"""Synthetic credential privacy regression tests."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.miwifi.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.miwifi.luci import LuciClient
from custom_components.miwifi.router_dump import DumpRedactor
from custom_components.miwifi.updater import _mask_log_secrets


KEYS = (
    "password",
    "pwd",
    "passwd",
    "pssswd",
    "pppoe_passwd",
    "PSsswd",
    "pass",
    "pppoe_pass",
    "wifi_pass",
    "vpn_pass",
    "admin_pass",
    "router_pass",
)

SYNTHETIC = "TEST_ONLY_MIWIFI_CREDENTIAL_3138"


def assert_hidden(value):
    assert SYNTHETIC not in json.dumps(value, default=str)


async def export_diagnostics(requests):
    updater = SimpleNamespace(
        data={},
        devices={},
        luci=SimpleNamespace(diagnostics=requests),
    )
    entry = SimpleNamespace(
        entry_id="synthetic-entry",
        as_dict=lambda: {},
    )

    module = "custom_components.miwifi.diagnostics"

    with (
        patch(f"{module}.async_get_updater", return_value=updater),
        patch(f"{module}._is_cb0401v2", return_value=False),
        patch(f"{module}.is_cb0401v2", return_value=False),
        patch(f"{module}.async_get_integrations", return_value={}),
        patch(f"{module}.build_mesh_support", return_value={}),
        patch(
            f"{module}.async_get_integration",
            new=AsyncMock(
                return_value=SimpleNamespace(version="3.13.7")
            ),
        ),
    ):
        return await async_get_config_entry_diagnostics(None, entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", KEYS)
async def test_ha_diagnostics_credentials(key):
    source = {
        "misystem/newstatus": {
            "content": {
                "code": 0,
                "wifi": [{key: SYNTHETIC}],
            },
        },
    }

    original = copy.deepcopy(source)
    result = await export_diagnostics(source)

    assert source == original
    assert_hidden(result)


@pytest.mark.parametrize("hide", [True, False])
@pytest.mark.parametrize("key", KEYS)
def test_dump_credentials(key, hide):
    source = {
        "wifi": [{key: SYNTHETIC}],
        "code": 0,
    }

    original = copy.deepcopy(source)
    result = DumpRedactor(hide).redact(source)

    assert source == original
    assert result["code"] == 0
    assert_hidden(result)


@pytest.mark.parametrize("key", KEYS)
def test_wan_log_credentials(key):
    source = {
        "info": {
            "details": {key: SYNTHETIC},
        },
        "code": 0,
    }

    original = copy.deepcopy(source)
    result = _mask_log_secrets(source)

    assert source == original
    assert result["code"] == 0
    assert_hidden(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"password": SYNTHETIC},
        f"password={SYNTHETIC}",
    ],
    ids=["structured-error", "non-json-response"],
)
async def test_luci_diagnostic_response(body):
    client = SimpleNamespace(diagnostics={})

    LuciClient._debug(
        client,
        "Synthetic response",
        "http://192.0.2.1/api",
        body,
        "misystem/newstatus",
    )

    result = await export_diagnostics(client.diagnostics)

    assert_hidden(result)


@pytest.mark.asyncio
async def test_query_string_remains_hidden():
    client = SimpleNamespace(diagnostics={})

    LuciClient._debug(
        client,
        "Synthetic request",
        "http://192.0.2.1/api",
        '{"code": 0}',
        f"xqnetwork/set_wifi?pwd={SYNTHETIC}",
    )

    assert "xqnetwork/set_wifi" in client.diagnostics

    result = await export_diagnostics(client.diagnostics)
    assert_hidden(result)