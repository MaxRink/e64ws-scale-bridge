"""Half Decent Scale (HDS) / OpenScale protocol adapter.

This is the one place that knows the HDS wire details shared by the host
bridge, the on-device daemon, the ESP32 gateway simulator and the Xenia
fixture:

* the HDS BLE service/characteristics and its 7- or 10-byte weight frames
  (``03 CE``/``03 CA`` + big-endian ``uint16`` in 0.1 g);
* the standard BLE Weight Scale (``181D``/``2A9D``) fallback parser;
* BLE kind aliases (``hds`` is the same service as ``decent``);
* Wi-Fi snapshot target parsing for ``hds.local``, ``host:port`` and
  ``ws://host[:port]/path``;
* strict extraction of grams/milliseconds from OpenScale/HDS status frames.

The adapter only parses and normalises data.  It never opens a socket, never
writes to a scale and never acts on the E64.
"""

from __future__ import annotations

import math
from numbers import Real
from typing import Any, Mapping
from urllib.parse import urlsplit

HDS_BLE_SERVICE = "0000fff0-0000-1000-8000-00805f9b34fb"
HDS_BLE_NOTIFY = "0000fff4-0000-1000-8000-00805f9b34fb"
HDS_BLE_WRITE = "000036f5-0000-1000-8000-00805f9b34fb"
GENERIC_BLE_SERVICE = "0000181d-0000-1000-8000-00805f9b34fb"
GENERIC_BLE_NOTIFY = "00002a9d-0000-1000-8000-00805f9b34fb"

HDS_WIFI_HOST = "hds.local"
HDS_WIFI_PORT = 80
HDS_WIFI_PATH = "/snapshot"

# ``decent`` is the historical name for the HDS BLE service.  Keep both names
# at the CLI and accept the friendly ``hds`` alias everywhere a kind is parsed.
BLE_KINDS = ("auto", "decent", "hds", "generic")
BLE_KIND_ALIASES = {"hds": "decent", "half-decent": "decent", "half_decent": "decent"}

LB_TO_G = 453.59237


def normalize_ble_kind(kind: str) -> str:
    """Return the canonical BLE kind (``auto``/``decent``/``generic``)."""

    if not isinstance(kind, str):
        raise ValueError("BLE kind must be a string")
    normalized = kind.strip().lower()
    normalized = BLE_KIND_ALIASES.get(normalized, normalized)
    if normalized not in ("auto", "decent", "generic"):
        raise ValueError(
            f"unknown BLE scale kind {kind!r}; choose auto, hds/decent or generic"
        )
    return normalized


def parse_hds_weight(payload: bytes) -> float | None:
    """Decent / Half Decent Scale 7- or 10-byte weight notification.

    Frames start with 0x03, carry a 0xCE or 0xCA command, then a big-endian
    16-bit weight in 0.1 g units.  Test frame ``03ce007b0000b6`` is 12.3 g.
    """

    if len(payload) not in (7, 10):
        return None
    if payload[0] != 0x03 or payload[1] not in (0xCE, 0xCA):
        return None
    return int.from_bytes(payload[2:4], "big") / 10.0


def parse_gatt_weight(payload: bytes) -> float | None:
    """Parse the standard BLE Weight Measurement characteristic (0x2A9D).

    Flags bit 0 selects imperial units.  The standard resolution is 0.005 kg
    (5 g) for SI and 0.01 lb for imperial.
    """

    if len(payload) < 3:
        return None
    flags = payload[0]
    raw = int.from_bytes(payload[1:3], "little")
    if flags & 0x01:
        return raw * 0.01 * LB_TO_G
    return raw * 5.0


def parse_ble_weight(payload: bytes, kind: str = "auto") -> float | None:
    """Parse one BLE notification for an HDS (decent) or generic scale.

    ``auto`` tries the fixed HDS layout first, then the standard GATT one.  The
    check must be ``is not None``: a valid 0 g frame parses to ``0.0``, which is
    falsy, and an ``or`` would read the same bytes as an imperial GATT
    measurement (934.4 g for 03ce00000000b6).
    """

    resolved = normalize_ble_kind(kind)
    if resolved == "decent":
        return parse_hds_weight(payload)
    if resolved == "generic":
        return parse_gatt_weight(payload)
    decent = parse_hds_weight(payload)
    if decent is not None:
        return decent
    return parse_gatt_weight(payload)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def typed_frame_reading(raw: Mapping[str, Any]) -> tuple[float, float] | None:
    """Extract ``(grams, ms)`` from an HDS/OpenScale status frame.

    Returns ``None`` when the typed status frame does not carry a usable
    reading instead of raising inside a stream loop.  Booleans, non-numeric
    strings, NaN/Infinity and negative timestamps are rejected: an unusable
    typed status frame is skipped rather than stopping the bridge or resetting
    the shot detector.  Untyped snapshot validation stays in the OpenScale
    frame parser and still raises on malformed input.
    """

    grams = _finite_number(raw.get("weight", raw.get("grams")))
    milliseconds = _finite_number(
        raw.get("ms", raw.get("timer_ms", raw.get("timestamp")))
    )
    if grams is None or milliseconds is None:
        return None
    if milliseconds < 0:
        return None
    return grams, milliseconds


def format_host(host: str) -> str:
    """Bracket an IPv6 literal for use in a URL; leave names/IPv4 untouched."""

    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def parse_hds_target(
    target: str,
    *,
    port: int | None = None,
    path: str | None = None,
) -> tuple[str, int, str]:
    """Normalise an HDS Wi-Fi target to ``(host, port, path)``.

    Accepted forms are ``hds.local``, ``hds.local:8080``,
    ``ws://hds.local/snapshot`` and ``http://hds.local:8080/custom``.  TLS
    schemes are refused with a clear reason because the snapshot endpoint is a
    plain local WebSocket.  Explicit ``port``/``path`` arguments are fallbacks
    used only when the target does not carry them.
    """

    if not isinstance(target, str) or not target.strip():
        raise ValueError("HDS Wi-Fi host must be a non-empty string")
    text = target.strip()
    if "://" not in text:
        text = "ws://" + text
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise ValueError(f"invalid HDS Wi-Fi target: {exc}") from None
    scheme = parts.scheme.lower()
    if scheme not in ("ws", "http"):
        raise ValueError(
            f"HDS Wi-Fi target must use ws:// or http://, not {scheme}://"
        )
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("HDS Wi-Fi target must not contain credentials")
    if not parts.hostname:
        raise ValueError("HDS Wi-Fi target has no host")
    try:
        parsed_port = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid HDS Wi-Fi port: {exc}") from None
    resolved_port = parsed_port if parsed_port is not None else port
    if resolved_port is None:
        resolved_port = HDS_WIFI_PORT
    if not 1 <= int(resolved_port) <= 65535:
        raise ValueError(f"the port must be 1..65535, not {resolved_port}")
    if parts.path and parts.path != "/":
        resolved_path = parts.path
    else:
        resolved_path = path or HDS_WIFI_PATH
    if not resolved_path.startswith("/"):
        resolved_path = "/" + resolved_path
    if parts.query:
        resolved_path += "?" + parts.query
    return parts.hostname, int(resolved_port), resolved_path
