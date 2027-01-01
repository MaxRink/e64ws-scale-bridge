#!/usr/bin/env python3
"""Simulate the ESP32 BLE gateway's HTTP side for dev/QEMU tests.

It runs the same shot detector as the host bridge, builds the same state
payload the ESP32 firmware sends, and POSTs it to the E64 `/api/v2/ingest`
endpoint.  The sample source can be synthetic, a JSONL replay, or a live
Half Decent Scale / OpenScale Wi-Fi stream (``--openscale/--hds``) or BLE
scale (``--ble``).  This lets the same HDS adapter path be tested end to end
before flashing ESP32 firmware.

    python3 tools/esp32_gateway_sim.py --host 127.0.0.1 --port 28082 \
        --token "$TOKEN" --synthetic --speed 20 --once
    python3 tools/esp32_gateway_sim.py --hds hds.local --token "$TOKEN" --once

The token is read from --token, --token-file or SCALE_BRIDGE_INGEST_TOKEN and
is never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

try:
    from tools.scale_bridge import (
        BleSource,
        ScaleSample,
        ShotDetector,
        iter_openscale,
        iter_replay,
    )
except ModuleNotFoundError:  # pragma: no cover - direct script execution
    from scale_bridge import (
        BleSource,
        ScaleSample,
        ShotDetector,
        iter_openscale,
        iter_replay,
    )


def synthetic_samples() -> Iterable[ScaleSample]:
    ms = 0
    for _ in range(8):
        yield ScaleSample(0.0, ms, source="esp32-sim")
        ms += 100
    # 18 g over 18 s -> a valid >15 s shot, then a stable hold.
    for step in range(1, 181):
        yield ScaleSample(step * 0.1, ms, source="esp32-sim")
        ms += 100
    for _ in range(20):
        yield ScaleSample(18.0, ms, source="esp32-sim")
        ms += 100
    for _ in range(10):
        yield ScaleSample(0.0, ms, source="esp32-sim")
        ms += 100


def state_payload(
    detector: ShotDetector,
    grams: float,
    ms: int,
    *,
    flow: float,
    last_shot: dict[str, Any] | None,
    shot_count: int,
    finishing_until: int,
    source: str = "esp32-sim",
) -> dict[str, Any]:
    if detector.active:
        phase = "serving"
        active_ms = int(ms - detector.start_ms)
    elif finishing_until > 0 and ms < finishing_until:
        phase = "finishing"
        active_ms = 0
    else:
        phase = "idle"
        active_ms = 0
    return {
        "source": source,
        "phase": phase,
        "live_grams": round(grams, 3),
        "live_ms": int(ms),
        "flow_g_s": round(flow, 3),
        "active_ms": active_ms,
        "finishing_until_ms": finishing_until,
        "shot_count": shot_count,
        "reconnects": 0,
        "error": "",
        "last_shot": last_shot,
    }


def resolve_token(args: argparse.Namespace) -> str:
    """Resolve the ingest token without ever echoing it.

    Precedence is explicit ``--token``, then ``--token-file``, then the
    ``SCALE_BRIDGE_INGEST_TOKEN`` environment fallback.  An explicit file must
    win even when the environment already has a token.
    """

    if args.token is not None:
        token = args.token.strip()
    elif args.token_file:
        if args.token_file == "-":
            raise ValueError("--token-file - is not supported; use a file or the environment")
        path = Path(args.token_file)
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            print(f"warning: {path} is mode {mode:o}; prefer 600", file=sys.stderr)
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"token file {path} is empty")
    else:
        token = os.environ.get("SCALE_BRIDGE_INGEST_TOKEN", "").strip()
    if not token:
        raise ValueError("provide --token, --token-file or SCALE_BRIDGE_INGEST_TOKEN")
    return token


def source_samples(args: argparse.Namespace) -> tuple[Iterable[ScaleSample], bool]:
    """Return ``(samples, needs_pacing)`` for the selected scale source."""

    if args.replay:
        return iter_replay(args.replay), True
    if args.openscale:
        return iter_openscale(
            args.openscale, port=args.openscale_port, timeout=args.timeout
        ), False
    if args.ble:
        return BleSource(
            args.ble, kind=args.ble_kind, scan_timeout=args.timeout
        ).samples(), False
    return synthetic_samples(), True


def post(url: str, token: str, payload: dict[str, Any], timeout: float) -> None:
    data = json.dumps(payload, separators=(",", ":")).encode()
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Scale-Token": token,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise RuntimeError(f"ingest HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise RuntimeError(f"ingest HTTP {exc.code}: {detail}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=28082)
    parser.add_argument("--path", default="/api/v2/ingest")
    parser.add_argument(
        "--token", default=None,
        help="ingest token (prefer --token-file or SCALE_BRIDGE_INGEST_TOKEN)",
    )
    parser.add_argument("--token-file", help="read the ingest token from a 0600 file")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--synthetic", action="store_true",
                        help="generate a valid 18 g shot (the default source)")
    source.add_argument("--replay", help="JSONL samples")
    source.add_argument(
        "--openscale", "--hds", dest="openscale",
        help="live Half Decent Scale / OpenScale Wi-Fi host or ws:// URL",
    )
    source.add_argument("--ble", help="live BLE scale address/UUID")
    parser.add_argument(
        "--openscale-port", type=int, default=None,
        help="snapshot port when the Wi-Fi host has none (default 80)",
    )
    parser.add_argument(
        "--ble-kind", choices=("auto", "decent", "hds", "generic"), default="auto",
    )
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--speed", type=float, default=1.0,
                        help="synthetic/replay playback speed")
    parser.add_argument("--post-every", type=int, default=2, help="post every N samples")
    parser.add_argument("--once", action="store_true", help="exit after the first shot + finishing window")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        token = resolve_token(args)
    except (OSError, ValueError) as exc:
        print(f"esp32-gateway-sim: {exc}", file=sys.stderr)
        return 2
    url = f"http://{args.host}:{args.port}{args.path}"
    samples, needs_pacing = source_samples(args)
    detector = ShotDetector()
    flow = 0.0
    last_g: float | None = None
    last_ms: int | None = None
    last_shot: dict[str, Any] | None = None
    shot_count = 0
    finishing_until = 0
    posted = 0
    try:
        for sample in samples:
            grams = float(sample.grams)
            ms = int(round(sample.ms))
            if last_g is not None and last_ms is not None and ms > last_ms:
                instant = max(0.0, (grams - last_g) / ((ms - last_ms) / 1000.0))
                flow = instant if flow == 0 else 0.7 * flow + 0.3 * instant
            last_g, last_ms = grams, ms
            shot = detector.add(ScaleSample(grams, sample.ms, source="esp32-sim"))
            if shot is not None:
                shot_count += 1
                last_shot = {
                    "mass_g": round(shot.mass_g, 3),
                    "duration_ms": round(shot.duration_ms, 1),
                    "valid": shot.valid,
                    "reason": shot.reason,
                    "at_ms": ms,
                }
                finishing_until = ms + 3000
                flow = 0.0
                print(f"shot: {shot.mass_g:.1f} g in {shot.duration_ms / 1000.0:.1f} s", flush=True)
            if args.once and last_shot is not None and ms >= finishing_until:
                # Keep the last POST a finishing state; do not overwrite it
                # with an idle sample at the window boundary.
                break
            if posted % max(1, args.post_every) == 0:
                payload = state_payload(
                    detector, grams, ms, flow=flow, last_shot=last_shot,
                    shot_count=shot_count, finishing_until=finishing_until,
                    source="esp32-sim" if needs_pacing and not args.replay else (
                        f"esp32-sim:{sample.source}" if sample.source else "esp32-sim"
                    ),
                )
                post(url, token, payload, args.timeout)
            posted += 1
            # Replay/synthetic samples need wall-clock pacing; a live Wi-Fi or
            # BLE source already emits at its own rate and must not be slowed.
            if needs_pacing and args.speed > 0:
                time.sleep(0.05 / args.speed)
    except (OSError, RuntimeError, ValueError) as exc:
        detail = str(exc).replace(token, "<redacted>") if token else str(exc)
        print(f"esp32-gateway-sim: {detail}", file=sys.stderr)
        return 1
    print(f"posted {posted} samples, shots={shot_count}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
