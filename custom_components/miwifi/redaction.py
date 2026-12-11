"""Shared credential redaction for diagnostic and log copies."""

from __future__ import annotations

import re
from urllib.parse import unquote_plus, quote, quote_plus

CREDENTIAL_FIELDS = frozenset({
    "password", "passwd", "pwd", "psswd", "pssswd",
    "pppoe_passwd", "passphrase", "token", "stok",
    "cookie", "authorization", "secret", "nonce",
    "privatekey", "psk", "key",
    "pass", "pppoe_pass", "wifi_pass", "vpn_pass",
    "admin_pass", "router_pass",
})

_SECRET_KEY = re.compile(
    r"password|passwd|ps+wd|pwd|passphrase|token|stok|"
    r"cookie|authorization|secret|nonce|privatekey|psk|key$"
)


def normalize_key(key):
    """Normalize capitalization and separators."""
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def is_credential_key(key):
    """Recognize credential keys, including vendor aliases."""
    normalized = normalize_key(key)
    return normalized in {
        "pass", "pppoepass", "wifipass", "vpnpass",
        "adminpass", "routerpass",
    } or bool(_SECRET_KEY.search(normalized))


def credential_keys(value):
    """Collect original credential keys for HA recursive redaction."""
    result = set()

    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str) and is_credential_key(key):
                result.add(key)
            result.update(credential_keys(child))

    elif isinstance(value, (list, tuple)):
        for child in value:
            result.update(credential_keys(child))

    return result


def redact_credentials(
    value, marker="**REDACTED**", extra_keys=(),
    preserve_empty=False,
):
    """Return a redacted copy without modifying operational data."""
    if isinstance(value, dict):
        return {
            key: (
                marker
                if (
                    is_credential_key(key)
                    or normalize_key(key) in extra_keys
                ) and (not preserve_empty or child)
                else redact_credentials(
                    child, marker, extra_keys, preserve_empty
                )
            )
            for key, child in value.items()
        }

    if isinstance(value, list):
        return [
            redact_credentials(
                child, marker, extra_keys, preserve_empty
            )
            for child in value
        ]

    if isinstance(value, tuple):
        return tuple(
            redact_credentials(
                child, marker, extra_keys, preserve_empty
            )
            for child in value
        )

    return value

_QUERY_PAIR = re.compile(
    r"""([?&])([A-Za-z0-9_.%+\-]+)=([^&#\s"'<>]*)"""
)

_PATH_TOKEN = re.compile(
    r"""(?i)(;stok=)[^/\s&#"'<>]+"""
)


def redact_url_credentials(value, marker="REDACTED"):
    """Remove credential values from URL parameters in exported text."""

    def replace_pair(match):
        key = unquote_plus(match.group(2))

        if is_credential_key(key):
            return f"{match.group(1)}{match.group(2)}={marker}"

        return match.group(0)

    value = _QUERY_PAIR.sub(replace_pair, value)
    return _PATH_TOKEN.sub(
        lambda match: match.group(1) + marker,
        value,
    )


def collect_credential_values(value, extra_keys=()):
    """Collect known credential strings from an export source."""
    secrets = set()

    def walk(item, private=False):
        if isinstance(item, dict):
            for key, child in item.items():
                walk(
                    child,
                    private
                    or is_credential_key(key)
                    or normalize_key(key) in extra_keys,
                )

        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child, private)

        elif (
            private
            and isinstance(item, str)
            and item
            and item not in {"REDACTED", "**REDACTED**", "***"}
        ):
            secrets.add(item)

    walk(value)
    return secrets


def _encoded_pattern(value):
    """Match URL hexadecimal escapes regardless of their case."""
    parts = []
    position = 0

    for match in re.finditer(r"%[0-9A-Fa-f]{2}", value):
        parts.append(re.escape(value[position:match.start()]))
        parts.append(f"(?i:{re.escape(match.group())})")
        position = match.end()

    parts.append(re.escape(value[position:]))
    return "".join(parts)


def credential_text_redactor(secrets=(), marker="REDACTED"):
    """Build a reusable redactor for known credential strings."""
    variants = set()

    for secret in secrets:
        if isinstance(secret, str) and secret:
            variants.update({
                secret,
                quote(secret, safe=""),
                quote_plus(secret, safe=""),
            })

    pattern = (
        re.compile("|".join(
            (
                r"(?<![A-Za-z0-9])"
                + _encoded_pattern(secret)
                + r"(?![A-Za-z0-9])"
                if len(secret) <= 3 and secret.isalnum()
                else _encoded_pattern(secret)
            )
            for secret in sorted(variants, key=lambda x: (-len(x), x))
        ))
        if variants else None
    )

    def text(item):
        item = redact_url_credentials(item, marker)

        if pattern:
            item = pattern.sub(lambda match: marker, item)

        return item

    return text


def unique_redacted_key(result, key):
    """Prevent overwritten dictionary entries after redaction."""
    if key not in result:
        return key

    base = str(key)
    index = 2

    while f"{base}_{index}" in result:
        index += 1

    return f"{base}_{index}"


def redact_echoes(value, secrets=(), marker="REDACTED"):
    """Redact known credential echoes in exported keys and text."""
    text = credential_text_redactor(secrets, marker)

    def walk(item):
        if isinstance(item, dict):
            result = {}

            for key, child in item.items():
                safe_key = text(key) if isinstance(key, str) else key

                safe_key = unique_redacted_key(result, safe_key)
                result[safe_key] = walk(child)

            return result

        if isinstance(item, list):
            return [walk(child) for child in item]

        if isinstance(item, tuple):
            return tuple(walk(child) for child in item)

        if isinstance(item, str):
            return text(item)

        return item

    return walk(value)
