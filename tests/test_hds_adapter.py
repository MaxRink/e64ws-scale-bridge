"""Tests for the shared Half Decent Scale (HDS) / OpenScale adapter."""

from __future__ import annotations

import math
import unittest

from tools.hds_adapter import (
    BLE_KIND_ALIASES,
    format_host,
    normalize_ble_kind,
    parse_ble_weight,
    parse_gatt_weight,
    parse_hds_target,
    parse_hds_weight,
    typed_frame_reading,
)


class HdsBleParserTests(unittest.TestCase):
    def test_hds_weight_frames(self) -> None:
        # 03 ce 00 7b 00 00 b6 -> 123 in 0.1 g = 12.3 g (7-byte frame)
        self.assertEqual(parse_hds_weight(bytes.fromhex("03ce007b0000b6")), 12.3)
        # 10-byte frame carries extra status/timer bytes; weight is bytes 2..3
        self.assertEqual(
            parse_hds_weight(bytes.fromhex("03ce007b0102030000b6")), 12.3
        )
        self.assertEqual(
            parse_hds_weight(bytes.fromhex("03ca00c80102030000b2")), 20.0
        )
        self.assertEqual(parse_hds_weight(bytes.fromhex("03ce00000000b6")), 0.0)

    def test_hds_weight_rejects_other_frames(self) -> None:
        for payload in (b"", bytes.fromhex("03aa007b0000b6"),
                        bytes.fromhex("010203"), bytes.fromhex("03ce007b")):
            with self.subTest(payload=payload):
                self.assertIsNone(parse_hds_weight(payload))

    def test_generic_gatt_units(self) -> None:
        self.assertAlmostEqual(parse_gatt_weight(bytes([0x00, 0xC8, 0x00])), 1000.0)
        self.assertAlmostEqual(parse_gatt_weight(bytes([0x01, 0x64, 0x00])), 453.59237)
        self.assertIsNone(parse_gatt_weight(b"\x00\x01"))

    def test_kind_aliases_and_auto_fallback(self) -> None:
        self.assertEqual(normalize_ble_kind("hds"), "decent")
        self.assertEqual(normalize_ble_kind(" HDS "), "decent")
        self.assertEqual(normalize_ble_kind("decent"), "decent")
        self.assertEqual(normalize_ble_kind("generic"), "generic")
        self.assertEqual(normalize_ble_kind("auto"), "auto")
        self.assertIn("hds", BLE_KIND_ALIASES)
        with self.assertRaises(ValueError):
            normalize_ble_kind("bogus")

        frame = bytes.fromhex("03ce007b0000b6")
        self.assertEqual(parse_ble_weight(frame, "hds"), 12.3)
        self.assertEqual(parse_ble_weight(frame, "auto"), 12.3)
        # Explicit generic must not read the HDS layout as imperial GATT.
        generic = parse_ble_weight(frame, "generic")
        self.assertIsNotNone(generic)
        self.assertNotAlmostEqual(generic or 0.0, 12.3)
        # auto keeps a legitimate 0 g HDS frame instead of falling through.
        self.assertEqual(parse_ble_weight(bytes.fromhex("03ce00000000b6"), "auto"), 0.0)


class HdsTypedFrameTests(unittest.TestCase):
    def test_reads_weight_or_grams_and_ms_aliases(self) -> None:
        self.assertEqual(
            typed_frame_reading({"weight": 12.5, "ms": 1000}), (12.5, 1000.0)
        )
        self.assertEqual(
            typed_frame_reading({"grams": 0, "timer_ms": 0}), (0.0, 0.0)
        )
        self.assertEqual(
            typed_frame_reading({"weight": 3, "timestamp": 400}), (3.0, 400.0)
        )

    def test_rejects_bool_non_number_non_finite_and_negative_ms(self) -> None:
        bad = [
            {"weight": True, "ms": 1},
            {"weight": 1, "ms": False},
            {"weight": "1.0", "ms": 1},
            {"weight": 1, "ms": math.nan},
            {"weight": math.inf, "ms": 1},
            {"weight": 1, "ms": -1},
            {"weight": 1},
            {"ms": 1},
            {},
        ]
        for frame in bad:
            with self.subTest(frame=frame):
                self.assertIsNone(typed_frame_reading(frame))


class HdsWifiTargetTests(unittest.TestCase):
    def test_accepted_target_forms(self) -> None:
        self.assertEqual(
            parse_hds_target("hds.local"), ("hds.local", 80, "/snapshot")
        )
        self.assertEqual(
            parse_hds_target("hds.local:8080"),
            ("hds.local", 8080, "/snapshot"),
        )
        self.assertEqual(
            parse_hds_target("hds.local/"),
            ("hds.local", 80, "/snapshot"),
        )
        self.assertEqual(
            parse_hds_target("ws://hds.local:8080/weigh"),
            ("hds.local", 8080, "/weigh"),
        )
        self.assertEqual(
            parse_hds_target("http://hds.local/snapshot?x=1"),
            ("hds.local", 80, "/snapshot?x=1"),
        )
        self.assertEqual(
            parse_hds_target("ws://[::1]:8123/snapshot"),
            ("::1", 8123, "/snapshot"),
        )
        # Explicit port/path are fallbacks only when the target has none.
        self.assertEqual(
            parse_hds_target("hds.local", port=9000, path="/custom"),
            ("hds.local", 9000, "/custom"),
        )
        self.assertEqual(
            parse_hds_target("hds.local:8080", port=9000),
            ("hds.local", 8080, "/snapshot"),
        )

    def test_format_host_brackets_ipv6_only(self) -> None:
        self.assertEqual(format_host("hds.local"), "hds.local")
        self.assertEqual(format_host("192.0.2.1"), "192.0.2.1")
        self.assertEqual(format_host("::1"), "[::1]")

    def test_rejected_targets(self) -> None:
        for target in (
            "", "   ", "wss://hds.local/snapshot", "ftp://hds.local/x",
            "user:pass@hds.local", "hds.local:0", "hds.local:70000",
            "ws://:80/snapshot",
        ):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    parse_hds_target(target)


if __name__ == "__main__":
    unittest.main()
