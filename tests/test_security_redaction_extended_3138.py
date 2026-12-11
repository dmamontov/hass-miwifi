"""Extended synthetic privacy and compatibility tests."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.miwifi.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.miwifi.router_dump import DumpRedactor
from custom_components.miwifi.updater import _mask_log_secrets


SECRET = "SYNTHETIC_EXTENDED_SECRET_3138"

SURFACES = (
    "diagnostics",
    "dump-private",
    "dump-full",
    "wan-log",
)


async def diagnostic_export(payload, config_data=None):
    updater = SimpleNamespace(
        data={},
        devices={},
        luci=SimpleNamespace(
            diagnostics={"misystem/newstatus": payload},
        ),
    )
    entry = SimpleNamespace(
        entry_id="synthetic-entry",
        as_dict=lambda: config_data or {},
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


async def export(surface, payload):
    if surface == "diagnostics":
        result = await diagnostic_export(payload)
        return result["requests"]["misystem/newstatus"]

    if surface == "dump-private":
        return DumpRedactor(True).redact(payload)

    if surface == "dump-full":
        return DumpRedactor(False).redact(payload)

    if surface == "wan-log":
        return _mask_log_secrets(payload)

    raise AssertionError("Unexpected surface")


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_repeated_credentials(surface):
    source = {
        "wifi": {
            "pssswd": SECRET,
        },
        "message": f"Repeated credential: {SECRET}",
        "details": [
            {
                f"echo-{SECRET}": "synthetic",
                "description": f"Repeated {SECRET}",
            },
        ],
        "code": 0,
    }

    original = copy.deepcopy(source)
    result = await export(surface, source)

    assert source == original
    assert result["code"] == 0
    assert SECRET not in json.dumps(result, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_credentials_in_response_url(surface):
    source = {
        "message": (
            "https://192.0.2.1/api?"
            f"passwd={SECRET}&code=0"
        ),
        "code": 0,
    }

    original = copy.deepcopy(source)
    result = await export(surface, source)

    assert source == original
    assert result["code"] == 0
    assert SECRET not in json.dumps(result, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_unverified_metadata_is_redacted(surface):
    source = {
        "password": SECRET,
        "password_set": True,
        "nonce_type": 1,
        "token_expiry": 3600,
        "connection": 1,
        "signal": -42,
        "code": 0,
    }

    original = copy.deepcopy(source)
    result = await export(surface, source)

    assert source == original
    assert SECRET not in json.dumps(result, default=str)

    # No supported diagnostic contract was established for these
    # synthetic fields. Keep conservative credential redaction.
    markers = {"REDACTED", "**REDACTED**", "***"}
    assert result["password_set"] in markers
    assert result["nonce_type"] in markers
    assert result["token_expiry"] in markers
    assert result["connection"] == 1
    assert result["signal"] == -42
    assert result["code"] == 0


@pytest.mark.parametrize("hide", [True, False])
def test_network_alias_consistency(hide):
    mac = "00:11:22:33:44:55"
    ip = "192.0.2.20"

    source = {
        "router": {
            "mac": mac,
            "ip": ip,
            "password": SECRET,
        },
        "topology": [
            {
                "mac": mac,
                "ip": ip,
            },
        ],
    }

    original = copy.deepcopy(source)
    result = DumpRedactor(hide).redact(source)

    assert source == original
    assert SECRET not in json.dumps(result, default=str)

    assert result["router"]["mac"] == result["topology"][0]["mac"]
    assert result["router"]["ip"] == result["topology"][0]["ip"]

    if hide:
        assert result["router"]["mac"] != mac
        assert result["router"]["ip"] != ip
    else:
        assert result["router"]["mac"] == mac
        assert result["router"]["ip"] == ip


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("secret", ["a", "1"])
async def test_short_credentials_preserve_operational_keys(
    surface, secret
):
    source = {
        "password": secret,
        "message": f"credential={secret}",
        "data": {"code": 0, "signal": -42},
        "connection": 1,
    }

    original = copy.deepcopy(source)
    result = await export(surface, source)

    assert source == original
    assert result["data"] == {"code": 0, "signal": -42}
    assert result["connection"] == 1
    marker = "***" if surface == "wan-log" else "REDACTED"
    assert result["message"] == f"credential={marker}"


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_pass_alias_does_not_mask_bypass(surface):
    source = {
        "pass": SECRET,
        "bypass": True,
        "code": 0,
    }

    result = await export(surface, source)

    assert SECRET not in json.dumps(result, default=str)
    assert result["bypass"] is True
    assert result["code"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("key", ["pass", "passwd"])
async def test_url_credentials_with_semicolon(surface, key):
    secret = "SYNTHETIC_3138;SYNTHETIC_TAIL_3138"
    source = {
        "message": (
            f"https://192.0.2.1/api?{key}={secret}&code=0"
        ),
        "code": 0,
    }

    original = copy.deepcopy(source)
    result = await export(surface, source)
    serialized = json.dumps(result, default=str)

    assert source == original
    assert "SYNTHETIC_3138" not in serialized
    assert "SYNTHETIC_TAIL_3138" not in serialized
    assert "&code=0" in result["message"]
    assert result["code"] == 0
