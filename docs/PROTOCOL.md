# E64 brew-event contract used by the bridge

The bridge sends a `GrinderAction` with `data.actionType = "AddBrewEvent"`:

```json
{
  "type": "GrinderAction",
  "msgId": 1,
  "data": {
    "actionType": "AddBrewEvent",
    "grindUuid": "<active-grind_log.grind_uuid>",
    "machineName": "scale-bridge",
    "groupHead": "0",
    "doseIndex": 1,
    "validity": true,
    "brewTimeMs": 24600,
    "brewWeightMg": 18000
  }
}
```

| Field | Unit | Notes |
|---|---|---|
| `grindUuid` | string | Active grind's `grind_log.grind_uuid`; supply with `--grind-uuid UUID` to correlate retries/replays. Falls back to a fresh random UUID per event when omitted. |
| `machineName` | string | bridge label |
| `groupHead` | string | `"0"` for the scale path |
| `doseIndex` | integer | invalid values fall back in the vendor parser |
| `validity` | bool | detector's >15 s result |
| `brewTimeMs` | integer | measured shot duration |
| `brewWeightMg` | integer | measured mass in milligrams |

The event is accepted only when the grinder is in the development profile.
Stock firmware closes the WSS connection. The bridge prints the event before
sending and requires `--apply --yes`.

## Grind UUID correlation

`grindUuid` is the UUID of the active grind row in the grinder's SQLite
`grind_log` table, not an arbitrary event id:

- `grind_log.grind_id` is the auto-increment primary key (SQLite `INTEGER`,
  surfaced as a 64-bit value in C++). `grind_log.grind_uuid` is the textual
  UUID; the vendor stores it as a 36-byte ASCII blob.
- `AddBrewEvent` carries `grindUuid` as a JSON string. The firmware parses it as
  a `QUuid` and resolves it to the internal 64-bit grind id via
  `GrindLogSql::grindIdForUuid` (see the research notes in
  `MaxRink/mahlkoenig-e64ws-local-research`, `docs/SQLITE_SCHEMA.md` and
  `docs/DEV_MODE_AND_LOCAL_CONTROL.md`).
- `GbsService::matchBrewEventToPending` compares that resolved 64-bit id
  (`event+0x40`) with `PendingBrew::Info+0x00`. On an id mismatch it only
  accepts the narrow discriminator fallbacks (`flow`, `e`, `a`) or the
  dose/recipe-type comparison, so a random UUID will not match a real pending
  grind.
- Formatting: use the canonical lowercase 36-character hyphenated UUID
  (`xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`) that `grind_log` holds. No wire
  string-length or UUID-range check was recovered, but an invalid or
  non-existent UUID cannot resolve to a `grind_log` row. The bridge
  normalises accepted UUID spellings to that canonical form and rejects
  malformed strings and the nil UUID before sending.

The bridge does not query the grinder's database. Supply the active grind's
UUID explicitly when starting a replay or send; reuse the same value on a
retry or replay so both reference the same pending grind:

```sh
python3 tools/scale_bridge.py --replay examples/shot.jsonl --once --json \
  --apply --yes --grinder 192.168.1.50 --token-file /tmp/e64.token \
  --grind-uuid 3f2a1c9e-0d4b-4e77-9a11-6b2f0c7d8e10
```

Without `--grind-uuid`, the bridge keeps its explicit fallback: it mints a
fresh random UUID for each `AddBrewEvent`. That is safe for recording a
standalone event with no pending grind, but it cannot correlate a retry or
satisfy pending-grind matching. Whether `AddBrewEvent` reaches GBS on
hardware is still open (the QEMU database failed the storage write); the
matching rule above is static evidence from firmware 1.16-24.

## Scale parsers

The parsers live in `tools/hds_adapter.py` and are shared by every tool; the
`--hds` CLI alias and `--ble-kind hds` name are accepted wherever the OpenScale
Wi-Fi or Decent BLE source is selected.

- **Half Decent Scale / Decent BLE 7/10-byte:** `03 CE/CA` + big-endian
  `uint16` in 0.1 g (service `FFF0`, notify `FFF4`).
- **Generic 0x2A9D:** flags bit 0 = imperial; SI resolution 0.005 kg, imperial
  0.01 lb.
- **OpenScale snapshot:** untyped `{"grams": number, "ms": number}` at 2/5/10 Hz.
  Typed status frames use `weight`/`grams` plus `ms`/`timer_ms`/`timestamp`;
  an unusable typed status frame (missing/non-numeric values, booleans,
  non-finite numbers or a negative timestamp) is skipped. Malformed untyped
  snapshot frames remain a protocol error on the host bridge; the on-device
  daemon logs and skips them. Typed frames are accepted by both paths.
