"""MiWifi diagnostic."""

from __future__ import annotations

import sys
import math
import re
from typing import Final
import urllib.parse
import homeassistant.components.persistent_notification as pn
from .const import DOMAIN, NAME
from .enum import Model, Mode
from .logger import _LOGGER
from .notifier import MiWiFiNotifier

from homeassistant.loader import async_get_integration

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    __version__ as HA_VERSION,
    CONF_ID,
    CONF_PASSWORD,
    CONF_TOKEN,
    CONF_URL,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant

from .updater import async_get_updater, async_get_integrations
from .mesh_diagnostics import SupportAliases, build_mesh_support
from .sensor import _is_cb0401v2
from .cpe_ipv6 import is_cb0401v2
from .redaction import (
    CREDENTIAL_FIELDS,
    collect_credential_values,
    credential_keys,
    redact_echoes,
)

TO_REDACT: Final = {
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_URL,
    CONF_TOKEN,
    CONF_ID,
    "routerId",
    "gateWay",
    "hostname",
    "ipv4",
    "ssid",
    "pwd",
} | CREDENTIAL_FIELDS

# CPE payloads can contain subscriber IDs and nested IPv4/IPv6 addresses.
CPE_REDACT: Final = TO_REDACT | {
    "mobile_net_info", "mobile_info", "mobile_ipv4info", "cpe_detect", "cpe_newstatus", "sms",
    "mobile_ipv4", "mobile_netmask", "mobile_gw", "mobile_dns", "wan_ip",
    "title", "name", "unique_id", "device_name", "device_mac_address", "device_hw_version", "serial", "sn",
    "ipv4info", "ipv6info", "ip", "ip_address", "mac", "ipaddr", "ip6addr", "lan_ip6addr",
    "lan_ip6prefix", "ip6gw", "dns", "imsi", "imei", "iccid",
}

_CLIENT_MAC = re.compile(r"^[0-9a-fA-F]{2}(?:(?P<sep>[:-])[0-9a-fA-F]{2})(?:(?P=sep)[0-9a-fA-F]{2}){4}$")
_CLIENT_NUMERIC_FIELDS = frozenset({"signal", "connection", "down_speed", "up_speed", "total_usage", "link_tx_rate", "link_rx_rate"})
_CLIENT_BOOLEAN_FIELDS = frozenset({"internet_blocked", "is_restored"})


def _cpe_client_diagnostics(devices: dict) -> dict:
    """Export only safe metrics and per-download pseudonyms, without mutation."""
    aliases = SupportAliases()
    result = {}
    for index, (key, device) in enumerate(devices.items()):
        # Even malformed keys may be sensitive; never include them verbatim.
        pseudonym = aliases.alias("mac", str(key) if key else f"unknown-{index}")
        row = {}
        if isinstance(device, dict):
            for field in ("mac", "router_mac", "optional_mac"):
                value = device.get(field)
                if isinstance(value, str) and _CLIENT_MAC.fullmatch(value.strip()):
                    row[field] = aliases.alias("mac", value)
            for field in ("entry_id", "updater_entry_id"):
                value = device.get(field)
                if isinstance(value, str) and value:
                    row[field] = aliases.alias("entry", value)
            for field in _CLIENT_NUMERIC_FIELDS:
                value = device.get(field)
                if (isinstance(value, (int, float)) and not isinstance(value, bool)
                        and -1e15 <= value <= 1e15 and math.isfinite(value)):
                    row[field] = value
            for field in _CLIENT_BOOLEAN_FIELDS:
                value = device.get(field)
                if isinstance(value, bool):
                    row[field] = value
            if device.get("signal_unit") in ("%", "dBm"):
                row["signal_unit"] = device["signal_unit"]
        result[pseudonym] = row
    return result


def _redact_diagnostic(value, redactions):
    """Preserve HA redaction semantics and include vendor credential keys."""
    return async_redact_data(
        value, redactions | credential_keys(value)
    )


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> dict:
    """Return diagnostics for a config entry."""

    updater = async_get_updater(hass, config_entry.entry_id)
    is_cpe = bool(updater and (_is_cb0401v2(updater) or is_cb0401v2(updater)))
    redactions = CPE_REDACT if is_cpe else TO_REDACT
    config_data = config_entry.as_dict()
    credential_sources = [config_data]
    _data: dict = {
        "config_entry": _redact_diagnostic(config_data, redactions)
    }
    _data["mesh_support"] = build_mesh_support(hass, async_get_integrations(hass))
    integration = await async_get_integration(hass, DOMAIN)
    _data["mesh_support"]["versions"] = {
        "home_assistant": HA_VERSION, "miwifi": integration.version,
    }

    if _updater := updater:
        if hasattr(_updater, "data"):
            credential_sources.append(_updater.data)
            _data["data"] = _redact_diagnostic(_updater.data, redactions)

        if hasattr(_updater, "devices"):
            credential_sources.append(_updater.devices)
            _data["devices"] = (_cpe_client_diagnostics(_updater.devices) if is_cpe
                                else _redact_diagnostic(_updater.devices, redactions))

        if len(_updater.luci.diagnostics) > 0:
            credential_sources.append(_updater.luci.diagnostics)
            _data["requests"] = _redact_diagnostic(
                {path.split("?", 1)[0]: ("**REDACTED**" if path.split("?", 1)[0].startswith(
                    ("xqdtcustom/", "xqmobile/")) else value)
                 for path, value in _updater.luci.diagnostics.items()},
                redactions,
            )

    secrets = collect_credential_values(credential_sources)
    return redact_echoes(_data, secrets)


async def suggest_unsupported_issue(
    hass: HomeAssistant,
    model: str | Model,
    compatibility: dict[str, bool | None],
    mode: Mode | str | None = None
) -> None:
    """Suggest adding a known model to the UNSUPPORTED registry based on compatibility check."""

    failed = [key for key, supported in compatibility.items() if supported is False]
    if not failed:
        return  # Nothing failed — no suggestion needed

    model_name = model.name if isinstance(model, Model) else str(model)

    if not model_name.isidentifier():
        await hass.async_add_executor_job(_LOGGER.warning,"[MiWiFi] Model name '%s' may not be valid for enum entry.", model_name)

    integration = await async_get_integration(hass, DOMAIN)
    if "homeassistant.const" in sys.modules:
        from homeassistant.const import __version__ as HA_VERSION
    else:
        HA_VERSION = "unknown"

    # Suggested code block
    code_lines = [f'    "{feature}": [Model.{model_name.upper()}],' for feature in failed]
    code_block = "UNSUPPORTED = {\n" + "\n".join(code_lines) + "\n}"

    checklist = "\n".join(f" * {feature}: ❌" for feature in failed)
    mode_str = mode.name if isinstance(mode, Mode) else str(mode or "unknown")
    

    body = (
        f"Model: {model_name}\n"
        f"Mode: {mode_str}\n\n"
        f"Failed compatibility checks:\n{checklist}\n\n"
        f"Suggested code for unsupported.py:\n\n"
        f"```python\n{code_block}\n```\n\n"
        f"Versions:\n"
        f" * MiWiFi Integration: {integration.version}\n"
        f" * Home Assistant: {HA_VERSION}"
    )

    issue_url = (
        f"{integration.issue_tracker}/new?title=" +
        urllib.parse.quote_plus(f"Update UNSUPPORTED registry for model {model_name}") +
        "&body=" +
        urllib.parse.quote_plus(body)
    )

    notifier = MiWiFiNotifier(hass)
    translations = await notifier.get_translations()
    notify = translations.get("notifications", {})

    title = notify.get("suggest_unsupported_title", "Unsupported model detected")
    message_template = notify.get(
        "suggest_unsupported_message",
        "🚫 This router failed some compatibility checks."
    )
    
    service_details = "\n".join(
        f"* feature: `{feature}`, model: `{model_name}`" for feature in failed
    )

    message = (
        f"{message_template}\n\n"
        f"{checklist}\n\n"
        f"<a href=\"{issue_url}\" target=\"_blank\">\n"
        f"📬 Create a GitHub issue to update unsupported.py\n"
        f"</a>\n\n"
        "To mark a feature unsupported, run `miwifi.add_unsupported` from "
        "Developer Tools → Actions with these values:\n"
        f"{service_details}"
    )

    await notifier.notify(message, title=title, notification_id=f"miwifi_unsupported_{model_name.lower()}")
