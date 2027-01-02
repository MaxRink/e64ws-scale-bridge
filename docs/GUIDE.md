# Setup guide

## 1. Install

```sh
git clone https://github.com/MaxRink/e64ws-scale-bridge.git
cd e64ws-scale-bridge
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -v
```

`websocket-client` is required for the E64 WSS and OpenScale `ws://` paths.
`bleak` is optional and only needed for BLE.

## 2. Choose the scale

### Half Decent Scale / OpenScale over Wi-Fi

The scale serves an unauthenticated WebSocket at `ws://<host>/snapshot` with
untyped `{"grams": ..., "ms": ...}` snapshots. Typed status frames carrying
`weight`/`grams` and `ms`/`timer_ms`/`timestamp` are also accepted; an unusable
typed status frame (missing/non-numeric/bool/non-finite values or a negative
timestamp) is skipped without ending the stream. A malformed untyped snapshot
frame (bad JSON, missing/wrong fields or negative `ms`) is still a protocol
error and ends the host bridge run with exit 2; the on-device daemon logs it
and keeps the connection open.

```sh
python3 tools/scale_bridge.py --hds hds.local --once --json
# --openscale is the same flag; full URLs and host:port work too:
python3 tools/scale_bridge.py --openscale ws://hds.local:80/snapshot --once
```

The scale should be on the same trusted LAN. No cloud account is used.

### Decent / Half Decent BLE

The notify characteristic is `0000FFF4-0000-1000-8000-00805F9B34FB` in service
`0000FFF0-...`. Weight frames are 7 or 10 bytes and start `03 CE`/`03 CA`
followed by a big-endian 16-bit value in 0.1 g.

```sh
python3 tools/scale_bridge.py --ble <address> --ble-kind hds --once
# --ble-kind decent is the historical spelling; --ble-kind auto detects the
# HDS FFF0 service first and falls back to the generic 0x181D service.
```

All HDS/OpenScale wire details are in the shared
[`tools/hds_adapter.py`](../tools/hds_adapter.py) adapter, so the host bridge,
the on-device daemon, the ESP32 ingest simulator and the Xenia emulator use the
same parser and validation rules.

### Generic BLE Weight Scale

Service `0x181D`, characteristic `0x2A9D`. The parser handles the SI/imperial
flag and the standard `0.005 kg` / `0.01 lb` resolution.

```sh
python3 tools/scale_bridge.py --ble <address> --ble-kind generic --once
```

## 3. Connect the E64

The bridge needs a local WSS token. On a development-mode grinder with an Owner
password set:

```sh
python3 tools/scale_bridge.py --openscale hds.local \
  --grinder 192.168.1.50 --login-role Owner --insecure --apply --yes
```

> **Owner passwords.** The 2026-11-18 unit now has an Owner password, so
> `--login-role Owner --password-file` works normally. On a unit with no Owner
> password, `login.php` auto-creates a session but `POST /rest_api/login`
> rejects the empty password and the UI's bearer header is the literal
> `$sessionToken`; `--login-role Owner` then fails with `Wrong password!`.
> Set an Owner password, pass a short-lived `--token`, or use the explicit
> `--allow-no-password` workaround on an owner-controlled device. See
> [LIVE_VALIDATION.md](LIVE_VALIDATION.md).

If you have a token already, pass `--token` and `--wss-port 9997`. Do not put a
token in shell history. The event is printed and flushed before it is sent, so
a failed send still leaves the audit line on stdout. With `--apply` the
grinder's response is printed afterwards as a second document (`--json`) or as
the `grinder:` line.

The client carries the token in the WSS URL query string, so the token comes
back from outside the process. A refused handshake raises with the peer's
headers and response body, and a grinder or proxy that echoes the Request-URI
in a 403 body echoes `?token=...` with it. (websocket-client does not quote the
URL itself on a failed handshake; the echo in the *body* is the real leak
vector, which is why redaction cannot be limited to messages this tool writes.)
Every message and the grinder's response payload are therefore redacted before
they are printed -- the token literal, `token=`/`access_token=` query values
(everything after the key, so a token containing `&` is not half redacted) and
any `Authorization` value, `Bearer` or not -- and the exception chain is cut so
the unredacted text cannot resurface in a traceback.

Read-only preflight before a write path:

```sh
python3 tools/scale_bridge.py --grinder 192.168.1.50 \
  --login-role Owner --password-file /tmp/e64-owner.pass --insecure --preflight
```

`--preflight` logs in, sends one `RequestDriverState`, prints the DD/NTC/fan
summary and exits. It never sends `AddBrewEvent`.

![Machine-to-machine screen](assets/machine-to-machine.png)

The grinder's Machine-to-Machine screen is where a local Xenia host is entered
for the stock path. The E64 WSS path above is separate and development-gated.

## 4. Shot detector

| Option | Default | Meaning |
|---|---:|---|
| `--baseline-samples` | 5 | samples used for the stable pre-shot baseline |
| `--start-threshold-g` | 0.5 | rise that starts a shot |
| `--stability-g` | 0.15 | allowed spread for the finish window |
| `--stable-ms` | 1000 | stable time before finishing |
| `--min-duration-ms` | 3000 | minimum detector window |
| `--valid-min-ms` | 15000 | Sync validity threshold |
| `--drop-threshold-g` | 2.0 | cup-removal drop |
| `--max-shot-ms` | 120000 | hard bound; a longer active shot closes as `timeout` |

The detector never guesses a stable baseline from a rising trend. It updates
the baseline only while the reading is within the stability tolerance, and
re-seeds it when the idle reading settles at a new level (the cup removed after
a shot, a drip tray, a re-tare). Without that re-seed the idle window would stay
frozen on the old level and the next shot would never be detected.

`--max-shot-ms` is a hard bound on an active shot. A reading that drifts and
never meets the `--stability-g` finish window (a cup that keeps moving, a stuck
sensor) would otherwise stay active forever and hold the on-device status in
serving. At the bound the shot is closed with `validity: false` and
`reason: "timeout"`, so the event is still reported and the next shot can start.
The bound becomes `REAL_EXTRACTION_TIME_MS` for the `finishing_ms` window, so a
timeout shot shows up in Xenia as a long extraction with `validity: false`; see
[REVIEW_FOLLOWUPS.md](REVIEW_FOLLOWUPS.md).

On the device the same three numbers come from `/db/scale-bridge/config.json`
(`max_shot_ms`, `finishing_ms`, `timeout`) and the flags above override the
file. Flags win, config is the fallback; see
[ON_DEVICE_INSTALL.md](ON_DEVICE_INSTALL.md).

## 5. Replay and troubleshooting

```sh
python3 tools/scale_bridge.py --replay examples/shot.jsonl --once --json
```

- No event printed: the sample rate is too low or the baseline never settled.
- Event is `validity: false`: the detected duration is under 15 s.
- `grindUuid` in a replayed/retried event changes: pass `--grind-uuid` with the
  active `grind_log.grind_uuid`; the default is a fresh random UUID per event.
  An invalid UUID is refused with exit 2 before anything is sent.
- `server closed the connection` on stock: expected; `AddBrewEvent` is dev-only.
- `the grinder refused AddBrewEvent: ...` (exit 3): the event was sent and the
  grinder declined it; the reason is on stderr. Exit 2 means it was never
  delivered. Stock firmware refuses `AddBrewEvent` (dev gated).
- `no WSS response from <host> within N s` (exit 2): the socket went silent for
  the whole `--timeout` budget. The client closes it and exits 2 instead of
  raising a traceback; run the command again to reconnect.
- TLS error: the vendor certificate is self-signed; use `--insecure` only on a
  trusted local network, or provide `--ca-file`.
- BLE import error: install `bleak`; BLE is not needed for replay or Wi-Fi.
- Wrong scale address/scheme: pass `hds.local`, `hds.local:8080` or a full
  `ws://...` URL; `wss://` is refused because the snapshot endpoint is plain
  local `ws://`.
- HDS simulator/emulator smoke test without a grinder:
  `python3 tools/esp32_gateway_sim.py --hds hds.local --token-file /tmp/ingest.token --once`
  or `python3 tools/xenia_emulator.py --hds hds.local`.

## 6. What is not automated

The bridge does not start or stop the grinder motor, change the burr setting,
calibrate the load cell, or write to the vendor cloud. On stock it produces a
measured shot; the operator enters the brew time or uses one of the stock
options in [STOCK_OPTIONS.md](STOCK_OPTIONS.md).
