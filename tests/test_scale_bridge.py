import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.scale_bridge import (
    BleSource,
    Shot,
    ShotDetector,
    ScaleSample,
    _print_record,
    _token_for,
    build_add_brew_event,
    build_parser,
    normalize_grind_uuid,
    iter_openscale as _iter_openscale,
    main,
    parse_ble_weight,
    parse_decent_weight,
    parse_gatt_weight,
)


class ScaleParserTests(unittest.TestCase):
    def test_decent_weight_frames(self) -> None:
        # 03 ce 00 7b 00 00 b6 -> command 0xCE, 0x007b = 123 -> 12.3 g
        self.assertEqual(parse_decent_weight(bytes.fromhex("03ce007b0000b6")), 12.3)
        self.assertEqual(
            parse_decent_weight(bytes.fromhex("03ce007b0102030000b6")), 12.3
        )
        self.assertEqual(
            parse_decent_weight(bytes.fromhex("03ca00c80102030000b2")), 20.0
        )

    def test_decent_weight_rejects_other_frames(self) -> None:
        self.assertIsNone(parse_decent_weight(b""))
        self.assertIsNone(parse_decent_weight(bytes.fromhex("03aa007b0000b6")))
        self.assertIsNone(parse_decent_weight(bytes.fromhex("010203")))

    def test_generic_gatt_weight_units(self) -> None:
        # flags 0 = kg, raw 200 * 0.005 kg = 1000 g
        self.assertAlmostEqual(parse_gatt_weight(bytes([0x00, 0xC8, 0x00])), 1000.0)
        # flags 1 = lb, raw 100 * 0.01 lb = 1 lb = 453.59237 g
        self.assertAlmostEqual(parse_gatt_weight(bytes([0x01, 0x64, 0x00])), 453.59237)
        self.assertIsNone(parse_gatt_weight(b"\x00"))

    def test_auto_parser_falls_back_to_generic(self) -> None:
        self.assertEqual(parse_ble_weight(bytes.fromhex("03ce007b0000b6"), "auto"), 12.3)
        self.assertAlmostEqual(
            parse_ble_weight(bytes([0x00, 0xC8, 0x00]), "auto"), 1000.0
        )

    def test_auto_parser_keeps_a_decent_zero_frame(self) -> None:
        # Regression: 0.0 is falsy, so ``decent or gatt`` used to parse the same
        # bytes as an imperial GATT frame and reported 934.4 g instead of 0 g.
        # 03 ce 0000 0000 b6 is a legitimate 0.0 g Decent notification.
        self.assertEqual(parse_ble_weight(bytes.fromhex("03ce00000000b6"), "auto"), 0.0)
        # The generic fallback must still work when the Decent parse declines.
        self.assertAlmostEqual(
            parse_ble_weight(bytes([0x00, 0xC8, 0x00]), "auto"), 1000.0
        )


class BleBackpressureTests(unittest.TestCase):
    """The notify callback must not grow memory without bound.

    BleSource notifies at the scale's rate while a synchronous detector drains
    the queue.  ``queue.Queue()`` was unbounded, so a consumer that stalled (a
    transport write in the CLI, a slow replay) let the backlog grow until the
    process died.
    """

    # The documented cap, pinned here as a value so the test fails on the
    # behaviour (an unbounded queue) and not on a missing attribute.
    MAX_QUEUE = 600

    def test_the_queue_is_bounded_and_keeps_the_newest_samples(self) -> None:
        source = BleSource("AA:BB:CC:DD:EE:FF")
        total = self.MAX_QUEUE * 3
        for index in range(total):
            source._offer(ScaleSample(float(index), float(index * 100)))
        self.assertEqual(source._queue.qsize(), self.MAX_QUEUE)
        self.assertEqual(source._dropped, total - self.MAX_QUEUE)
        oldest = source._queue.get_nowait()
        self.assertEqual(oldest.grams, float(total - self.MAX_QUEUE))

    def test_the_end_of_stream_sentinel_still_fits(self) -> None:
        # A plain put() would block forever on a full queue and the consumer
        # would never see the sentinel.
        source = BleSource("AA:BB:CC:DD:EE:FF")
        for index in range(self.MAX_QUEUE + 10):
            source._offer(ScaleSample(float(index), float(index)))
        source._offer(None)
        drained = []
        while True:
            item = source._queue.get_nowait()
            drained.append(item)
            if item is None:
                break
        self.assertIsNone(drained[-1])

    def test_notifications_go_through_the_bounded_path(self) -> None:
        # Deliberately uses only what both the old and the new class expose, so
        # this one fails on behaviour (a growing queue) rather than on a
        # missing attribute.
        source = BleSource("AA:BB:CC:DD:EE:FF", kind="decent")
        frame = bytearray.fromhex("03ce007b0000b6")  # 12.3 g
        for _ in range(self.MAX_QUEUE + 50):
            source._on_notify(None, frame)
        self.assertEqual(source._queue.qsize(), self.MAX_QUEUE)
        self.assertEqual(source._dropped, 50)


class ShotDetectorTests(unittest.TestCase):
    def _feed(self, detector: ShotDetector, points: list[tuple[float, float]]):
        shot = None
        for grams, ms in points:
            shot = detector.add(ScaleSample(grams, ms)) or shot
        return shot

    def test_detects_a_stable_shot(self) -> None:
        detector = ShotDetector(
            baseline_samples=3,
            min_duration_ms=1000.0,
            valid_min_ms=3000.0,
            stable_ms=1000.0,
        )
        points = [
            (0.0, 0.0), (0.0, 500.0), (0.0, 1000.0),
            (2.0, 1500.0), (6.0, 2000.0), (12.0, 2500.0),
            (18.0, 3000.0), (20.0, 3500.0), (20.0, 4000.0),
            (20.05, 4500.0), (20.0, 5000.0),
        ]
        shot = self._feed(detector, points)
        self.assertIsNotNone(shot)
        assert shot is not None
        self.assertAlmostEqual(shot.mass_g, 20.0, places=1)
        self.assertGreaterEqual(shot.duration_ms, 3000.0)
        self.assertTrue(shot.valid)
        self.assertEqual(shot.reason, "stable weight")

    def test_short_shot_is_invalid_but_reported(self) -> None:
        detector = ShotDetector(
            baseline_samples=2,
            min_duration_ms=200.0,
            valid_min_ms=15000.0,
            stable_ms=200.0,
        )
        points = [
            (0.0, 0.0), (0.0, 100.0),
            (1.0, 200.0), (5.0, 400.0), (5.0, 600.0), (5.0, 800.0),
        ]
        shot = self._feed(detector, points)
        self.assertIsNotNone(shot)
        assert shot is not None
        self.assertFalse(shot.valid)
        self.assertGreater(shot.mass_g, 0)

    def test_cup_removal_ends_the_shot(self) -> None:
        detector = ShotDetector(
            baseline_samples=2,
            min_duration_ms=500.0,
            stable_ms=10_000.0,
            drop_threshold_g=2.0,
        )
        points = [
            (0.0, 0.0), (0.0, 100.0),
            (2.0, 200.0), (20.0, 700.0), (20.0, 900.0), (2.0, 1100.0),
        ]
        shot = self._feed(detector, points)
        self.assertIsNotNone(shot)
        assert shot is not None
        self.assertEqual(shot.reason, "cup removed / weight drop")
        self.assertAlmostEqual(shot.mass_g, 20.0, places=1)

    def test_never_flat_series_times_out_instead_of_hanging(self) -> None:
        # A 5 minute stable 18 g plateau with a 0.2 g wobble never satisfies the
        # <=0.15 g finish window.  The max-shot bound must close it, otherwise
        # the detector stays active forever and wedges the on-device status.
        detector = ShotDetector(min_duration_ms=1000.0)
        self._feed(detector, [(0.0, ms) for ms in (0.0, 200.0, 400.0, 600.0, 800.0)])
        shot = None
        grams = 18.0
        for ms in range(1000, 301_000, 500):
            shot = detector.add(ScaleSample(grams, float(ms)))
            grams = 18.2 if grams == 18.0 else 18.0
            if shot is not None:
                break
        self.assertIsNotNone(shot, "an active shot must not stay active forever")
        assert shot is not None
        self.assertEqual(shot.reason, "timeout")
        self.assertFalse(shot.valid)
        self.assertFalse(detector.active)
        self.assertLessEqual(shot.duration_ms, 300_000.0)

    def test_max_shot_ms_is_configurable_and_invalid(self) -> None:
        self.assertEqual(ShotDetector().max_shot_ms, 120_000.0)
        detector = ShotDetector(min_duration_ms=1000.0, max_shot_ms=30_000.0)
        self._feed(detector, [(0.0, ms) for ms in (0.0, 200.0, 400.0, 600.0, 800.0)])
        shot = None
        grams = 18.0
        for ms in range(1000, 60_000, 500):
            shot = detector.add(ScaleSample(grams, float(ms)))
            grams = 18.2 if grams == 18.0 else 18.0
            if shot is not None:
                break
        self.assertIsNotNone(shot)
        assert shot is not None
        self.assertEqual(shot.reason, "timeout")
        self.assertAlmostEqual(shot.duration_ms, 30_000.0, places=1)
        self.assertAlmostEqual(shot.mass_g, 18.0, places=1)
        with self.assertRaises(ValueError):
            ShotDetector(max_shot_ms=0.0)

    def test_stable_shot_still_finishes_before_the_bound(self) -> None:
        detector = ShotDetector(
            baseline_samples=3,
            min_duration_ms=1000.0,
            valid_min_ms=3000.0,
            stable_ms=1000.0,
            max_shot_ms=30_000.0,
        )
        points = [
            (0.0, 0.0), (0.0, 500.0), (0.0, 1000.0),
            (2.0, 1500.0), (6.0, 2000.0), (12.0, 2500.0),
            (18.0, 3000.0), (20.0, 3500.0), (20.0, 4000.0),
            (20.05, 4500.0), (20.0, 5000.0),
        ]
        shot = self._feed(detector, points)
        self.assertIsNotNone(shot)
        assert shot is not None
        self.assertEqual(shot.reason, "stable weight")
        self.assertTrue(shot.valid)

    def test_idle_reseeds_after_the_cup_is_removed(self) -> None:
        # Regression: after a shot the idle window seeded on the post-shot
        # level (the cup still on the scale) and then froze when the cup was
        # removed, so the next shot never started again.
        detector = ShotDetector(
            baseline_samples=3,
            min_duration_ms=1000.0,
            valid_min_ms=1000.0,
            stable_ms=500.0,
        )
        first = self._feed(detector, [
            (0.0, 0.0), (0.0, 200.0), (0.0, 400.0),
            (2.0, 600.0), (10.0, 800.0),
            (18.0, 1000.0), (18.0, 1200.0), (18.0, 1400.0), (18.0, 1600.0),
        ])
        self.assertIsNotNone(first)
        assert first is not None
        self.assertAlmostEqual(first.mass_g, 18.0, places=1)
        # The cup is still on the scale, so the idle baseline seeds at 18 g.
        self._feed(detector, [(18.0, ms) for ms in (1800.0, 2000.0, 2200.0, 2400.0)])
        # ... and is then removed: the idle level is 0 g, far outside the window.
        self._feed(detector, [(0.0, ms) for ms in (2600.0, 2800.0, 3000.0, 3200.0)])
        second = self._feed(detector, [
            (2.0, 3400.0), (10.0, 3600.0),
            (18.0, 3800.0), (18.0, 4000.0), (18.0, 4200.0), (18.0, 4400.0),
        ])
        self.assertIsNotNone(second, "the detector must re-arm after the level moved")
        assert second is not None
        self.assertAlmostEqual(second.baseline_g, 0.0, places=3)
        self.assertAlmostEqual(second.mass_g, 18.0, places=1)

    def test_idle_drift_reseeds_instead_of_keeping_a_stale_baseline(self) -> None:
        detector = ShotDetector(baseline_samples=3, start_threshold_g=0.5)
        self._feed(detector, [(0.0, 0.0), (0.0, 200.0), (0.0, 400.0)])
        # A single 0.3 g step is above the 0.15 g stability window but below the
        # 0.5 g start threshold: the resting level is now 0.3 g.
        self._feed(detector, [(0.3, ms) for ms in (600.0, 800.0, 1000.0, 1200.0)])
        # A 0.4 g rise from that level is not a shot.  With a frozen 0 g
        # baseline the same rise looks like a 0.7 g rise and starts a phantom
        # shot.
        self._feed(detector, [(0.7, 1400.0)])
        self.assertFalse(detector.active)
        self.assertAlmostEqual(detector._baseline, 0.3, places=3)

    def test_rejects_non_monotonic_timestamps(self) -> None:
        detector = ShotDetector()
        detector.add(ScaleSample(0.0, 10.0))
        with self.assertRaises(ValueError):
            detector.add(ScaleSample(0.0, 10.0))


class EventTests(unittest.TestCase):
    def test_event_units_and_keys(self) -> None:
        shot = Shot(
            start_ms=100.0,
            end_ms=27_000.0,
            duration_ms=26_900.0,
            baseline_g=0.0,
            mass_g=18.4,
            peak_g=18.4,
            sample_count=270,
            valid=True,
            reason="stable weight",
        )
        event = build_add_brew_event(shot, dose_index=2, machine_name="test")
        self.assertEqual(
            set(event),
            {
                "grindUuid", "machineName", "groupHead", "doseIndex",
                "validity", "brewTimeMs", "brewWeightMg",
            },
        )
        self.assertEqual(event["brewWeightMg"], 18400)
        self.assertEqual(event["brewTimeMs"], 26900)
        self.assertTrue(event["validity"])
        self.assertEqual(event["doseIndex"], 2)
        self.assertEqual(event["machineName"], "test")

    def test_event_rejects_empty_shot(self) -> None:
        shot = Shot(0, 0, 0, 0, 0, 0, 0, False, "none")
        with self.assertRaises(ValueError):
            build_add_brew_event(shot)


class GrindUuidTests(unittest.TestCase):
    """The wire grindUuid must be the active grind_log UUID, not a fresh roll.

    ``GbsService::matchBrewEventToPending`` compares the event's internal
    64-bit grind id (resolved from this UUID via ``GrindLogSql::grindIdForUuid``)
    with the pending grind.  A retry or replay therefore has to carry the same
    UUID that the grinder used for the original grind.
    """

    UUID = "3F2A1C9E-0D4B-4E77-9A11-6B2F0C7D8E10"
    CANONICAL = "3f2a1c9e-0d4b-4e77-9a11-6b2f0c7d8e10"

    @staticmethod
    def _shot() -> Shot:
        return Shot(
            start_ms=0.0,
            end_ms=24_600.0,
            duration_ms=24_600.0,
            baseline_g=0.0,
            mass_g=18.0,
            peak_g=18.0,
            sample_count=246,
            valid=True,
            reason="stable weight",
        )

    def test_supplied_grind_uuid_is_canonicalised_and_reused(self) -> None:
        first = build_add_brew_event(self._shot(), grind_uuid=self.UUID)
        second = build_add_brew_event(self._shot(), grind_uuid=self.UUID)
        self.assertEqual(first["grindUuid"], self.CANONICAL)
        self.assertEqual(second["grindUuid"], first["grindUuid"])
        self.assertEqual(normalize_grind_uuid("3f2a1c9e0d4b4e779a116b2f0c7d8e10"),
                         self.CANONICAL)

    def test_fallback_generates_a_fresh_uuid_per_event(self) -> None:
        first = build_add_brew_event(self._shot())
        second = build_add_brew_event(self._shot())
        self.assertNotEqual(first["grindUuid"], second["grindUuid"])
        for event in (first, second):
            self.assertEqual(len(event["grindUuid"]), 36)
            self.assertEqual(normalize_grind_uuid(event["grindUuid"]),
                             event["grindUuid"])

    def test_invalid_grind_uuid_is_refused(self) -> None:
        for value in ("", "not-a-uuid", "00000000-0000-0000-0000-000000000000", 123):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_grind_uuid(value)
                with self.assertRaises(ValueError):
                    build_add_brew_event(self._shot(), grind_uuid=value)  # type: ignore[arg-type]

    def _replay(self, directory: str) -> str:
        path = os.path.join(directory, "shot.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            for grams, ms in ApplyAuditTests.POINTS:
                handle.write(json.dumps({"grams": grams, "ms": float(ms)}) + "\n")
        return path

    def _args(self, replay: str, *extra: str) -> list[str]:
        return [
            "--replay", replay, "--grinder", "192.0.2.1", "--token", "test-token",
            "--apply", "--yes", "--once",
            "--baseline-samples", "2", "--min-duration-ms", "400",
            "--valid-min-ms", "400", "--stable-ms", "200",
            *extra,
        ]

    def test_replay_and_retry_use_the_supplied_grind_uuid(self) -> None:
        sent: list[dict] = []

        def capture(*args: object, **_kwargs: object) -> dict:
            sent.append(dict(args[2]))  # type: ignore[arg-type]
            return {"success": True}

        with tempfile.TemporaryDirectory() as tmp:
            replay = self._replay(tmp)
            with mock.patch("tools.scale_bridge.send_add_brew_event", capture):
                for _ in range(2):
                    with contextlib.redirect_stdout(io.StringIO()), \
                            contextlib.redirect_stderr(io.StringIO()):
                        code = main(self._args(replay, "--grind-uuid", self.UUID))
                    self.assertEqual(code, 0)
        self.assertEqual(len(sent), 2)
        self.assertEqual([event["grindUuid"] for event in sent],
                         [self.CANONICAL, self.CANONICAL])

    def test_cli_refuses_an_invalid_grind_uuid_before_sending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            replay = self._replay(tmp)
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch("tools.scale_bridge.send_add_brew_event") as send, \
                    contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = main(self._args(replay, "--grind-uuid", "garbage"))
            self.assertEqual(code, 2)
            send.assert_not_called()
            self.assertIn("grind UUID", stderr.getvalue())


class ApplyAuditTests(unittest.TestCase):
    """The event is printed before the grinder write.

    These tests use an in-memory stdout, so they pin the *order* only; the
    flush that the guarantee also needs is pinned in ``AuditFlushTests``,
    which writes to a real file.
    """

    POINTS = [
        (0.0, 0.0), (0.0, 200.0),
        (2.0, 400.0), (10.0, 600.0),
        (18.0, 800.0), (18.0, 1000.0), (18.0, 1200.0),
    ]

    def _replay(self, directory: str) -> str:
        path = os.path.join(directory, "shot.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            for grams, ms in self.POINTS:
                handle.write(json.dumps({"grams": grams, "ms": float(ms)}) + "\n")
        return path

    def _args(self, replay: str, *extra: str) -> list[str]:
        return [
            "--replay", replay, "--grinder", "192.0.2.1", "--token", "test-token",
            "--apply", "--yes", "--once",
            "--baseline-samples", "2", "--min-duration-ms", "400",
            "--valid-min-ms", "400", "--stable-ms", "200",
            *extra,
        ]

    def test_event_line_is_flushed_before_a_failing_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            replay = self._replay(tmp)
            output = io.StringIO()
            seen: dict[str, str] = {}

            def failing_send(*_args: object, **_kwargs: object) -> dict:
                seen["at_send"] = output.getvalue()
                raise RuntimeError("transport refused the connection")

            with mock.patch("tools.scale_bridge.send_add_brew_event", failing_send):
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    code = main(self._args(replay))

            text = output.getvalue()
            self.assertEqual(code, 2)
            # The audit record is on stdout before the transport is used.
            self.assertIn("brewWeightMg", seen["at_send"])
            self.assertNotIn("transport refused", seen["at_send"])
            # ... and it still precedes the error the CLI reports.
            self.assertIn("transport refused the connection", text)
            self.assertLess(
                text.index("brewWeightMg"), text.index("transport refused the connection")
            )

    def test_response_is_printed_after_the_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            replay = self._replay(tmp)
            output = io.StringIO()
            seen: dict[str, str] = {}

            def ok_send(*_args: object, **_kwargs: object) -> dict:
                seen["at_send"] = output.getvalue()
                return {"success": True}

            with mock.patch("tools.scale_bridge.send_add_brew_event", ok_send):
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    code = main(self._args(replay))

            self.assertEqual(code, 0)
            self.assertIn("brewWeightMg", seen["at_send"])
            self.assertNotIn("success", seen["at_send"])
            text = output.getvalue()
            self.assertLess(text.index("brewWeightMg"), text.index('"success"'))

    def test_json_mode_keeps_the_event_and_the_response_separate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            replay = self._replay(tmp)
            output = io.StringIO()

            def ok_send(*_args: object, **_kwargs: object) -> dict:
                return {"success": True}

            with mock.patch("tools.scale_bridge.send_add_brew_event", ok_send):
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    code = main(self._args(replay, "--json"))

            self.assertEqual(code, 0)
            decoder = json.JSONDecoder()
            text = output.getvalue()
            documents = []
            index = 0
            while True:
                while index < len(text) and text[index].isspace():
                    index += 1
                if index >= len(text):
                    break
                document, index = decoder.raw_decode(text, index)
                documents.append(document)
            self.assertEqual(len(documents), 2)
            self.assertNotIn("response", documents[0])
            self.assertEqual(documents[0]["event"]["brewWeightMg"], 18000)
            self.assertEqual(documents[1], {"response": {"success": True}})


class RejectedActionTests(unittest.TestCase):
    """A refusal by the grinder must not look like a delivered event."""

    TOKEN = "s3cr3t-token-value"
    # The documented exit status for "sent and refused", pinned here on
    # purpose: it is a contract with the operator's scripts, not an internal
    # constant of this file.
    REFUSED_EXIT = 3

    def _args(self, replay: str) -> list[str]:
        return [
            "--replay", replay, "--grinder", "192.0.2.1", "--token", self.TOKEN,
            "--apply", "--yes", "--once",
            "--baseline-samples", "2", "--min-duration-ms", "400",
            "--valid-min-ms", "400", "--stable-ms", "200",
        ]

    def _run(self, response: dict) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "shot.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                for grams, ms in ApplyAuditTests.POINTS:
                    handle.write(json.dumps({"grams": grams, "ms": float(ms)}) + "\n")
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch("tools.scale_bridge.send_add_brew_event",
                            return_value=response), \
                    contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = main(self._args(path))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_refused_add_brew_event_exits_non_zero_and_says_why(self) -> None:
        code, stdout, stderr = self._run(
            {"success": False, "error": "AddBrewEvent not permitted (dev gated)"}
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(code, self.REFUSED_EXIT)
        self.assertIn("AddBrewEvent not permitted (dev gated)", stderr)
        self.assertIn("refused AddBrewEvent", stderr)
        # The audit record is still printed before the refusal is reported.
        self.assertIn("brewWeightMg", stdout)

    def test_accepted_add_brew_event_still_exits_zero(self) -> None:
        code, _, stderr = self._run({"success": True})
        self.assertEqual(code, 0)
        self.assertNotIn("refused", stderr)

    def test_a_refusal_without_a_reason_still_fails_loudly(self) -> None:
        code, _, stderr = self._run({"success": False})
        self.assertEqual(code, self.REFUSED_EXIT)
        self.assertIn("no reason", stderr)

    def test_a_response_without_success_keeps_the_old_behaviour(self) -> None:
        # Only an explicit success:false is a refusal; an older payload that
        # does not carry the field must not start failing.
        code, _, stderr = self._run({"type": "GrinderActionResult", "refId": 1})
        self.assertEqual(code, 0)
        self.assertNotIn("refused", stderr)

    def test_the_refusal_reason_is_redacted(self) -> None:
        code, stdout, stderr = self._run({
            "success": False,
            "error": f"denied while talking to wss://192.0.2.1:9997/?token={self.TOKEN}",
        })
        self.assertEqual(code, self.REFUSED_EXIT)
        self.assertNotIn(self.TOKEN, stderr)
        self.assertIn("<redacted>", stderr)


class AuditFlushTests(unittest.TestCase):
    """Pin the flush that the audit guarantee depends on.

    ``redirect_stdout(io.StringIO())`` cannot tell a flushed print from a
    buffered one, so deleting ``sys.stdout.flush()`` from ``_print_record``
    used to leave the suite green.  These two tests write to a real file
    instead: bytes are on disk only after a flush, and a hard ``os._exit``
    skips every remaining buffer.
    """

    POINTS = ApplyAuditTests.POINTS

    CRASH_SCRIPT = """
import os
import sys

sys.path.insert(0, sys.argv[1])
from tools import scale_bridge


def crash(*_args, **_kwargs):
    # The transport takes the process down before the interpreter can flush
    # anything at exit: only an explicit flush survives.
    os._exit(9)


scale_bridge.send_add_brew_event = crash
raise SystemExit(scale_bridge.main(sys.argv[2:]))
"""

    def _args(self, replay: str) -> list[str]:
        return [
            "--replay", replay, "--grinder", "192.0.2.1", "--token", "test-token",
            "--apply", "--yes", "--once",
            "--baseline-samples", "2", "--min-duration-ms", "400",
            "--valid-min-ms", "400", "--stable-ms", "200",
        ]

    def _replay(self, tmp: str) -> str:
        path = os.path.join(tmp, "shot.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            for grams, ms in self.POINTS:
                handle.write(json.dumps({"grams": grams, "ms": float(ms)}) + "\n")
        return path

    def test_the_record_reaches_a_real_file_before_the_handle_is_closed(self) -> None:
        record = {
            "shot": {"mass_g": 18.0, "duration_ms": 600.0, "valid": True,
                     "reason": "stable weight"},
            "event": {"brewWeightMg": 18000, "brewTimeMs": 600, "validity": True},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.txt"
            handle = open(path, "w", encoding="utf-8")
            try:
                with contextlib.redirect_stdout(handle):
                    _print_record(record, as_json=False)
                # Nothing has closed or flushed *handle* here: the only way
                # these bytes can be on disk is _print_record's own flush.
                self.assertIn("brewWeightMg=18000", path.read_text(encoding="utf-8"))
            finally:
                handle.close()

    def test_the_record_survives_a_transport_that_kills_the_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            replay = self._replay(tmp)
            audit = Path(tmp) / "audit.txt"
            with open(audit, "w", encoding="utf-8") as handle:
                proc = subprocess.run(
                    [sys.executable, "-c", self.CRASH_SCRIPT,
                     str(Path(__file__).resolve().parent.parent), *self._args(replay)],
                    stdout=handle,
                    stderr=subprocess.DEVNULL,
                    timeout=120,
                    check=False,
                )
            self.assertEqual(proc.returncode, 9, "the crash path must have run")
            text = audit.read_text(encoding="utf-8")
            self.assertIn("brewWeightMg", text)
            self.assertNotIn("response", text)


class TransportFailureTests(unittest.TestCase):
    """A transport OSError is exit 2 with a redacted message, not a traceback."""

    TOKEN = "s3cr3t-token-value"

    def test_a_send_oserror_is_exit_2_and_hides_the_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "shot.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                for grams, ms in ApplyAuditTests.POINTS:
                    handle.write(json.dumps({"grams": grams, "ms": float(ms)}) + "\n")
            stdout, stderr = io.StringIO(), io.StringIO()

            def boom(*_args: object, **_kwargs: object) -> dict:
                raise OSError(
                    f"send failed for wss://192.0.2.1:9997/?token={self.TOKEN}"
                )

            with mock.patch("tools.scale_bridge.send_add_brew_event", boom), \
                    contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = main([
                    "--replay", path, "--grinder", "192.0.2.1",
                    "--token", self.TOKEN, "--apply", "--yes", "--once",
                    "--baseline-samples", "2", "--min-duration-ms", "400",
                    "--valid-min-ms", "400", "--stable-ms", "200",
                ])
        self.assertEqual(code, 2)
        message = stderr.getvalue()
        self.assertIn("send failed", message)
        self.assertNotIn(self.TOKEN, message)
        self.assertIn("<redacted>", message)
        # The audit record is still there: the event was printed before the send.
        self.assertIn("brewWeightMg", stdout.getvalue())


class CliPreflightTests(unittest.TestCase):
    def test_preflight_accepts_password_file(self) -> None:
        args = build_parser().parse_args([
            "--replay", "shot.jsonl", "--grinder", "192.0.2.1",
            "--preflight", "--allow-no-password", "--password-file", "/tmp/pw",
        ])
        self.assertTrue(args.preflight)
        self.assertTrue(args.allow_no_password)
        self.assertEqual(args.password_file, "/tmp/pw")

    def test_preflight_requires_grinder(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--replay", "shot.jsonl", "--preflight"])

    def test_preflight_rejects_apply(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--replay", "shot.jsonl", "--grinder", "192.0.2.1",
                  "--preflight", "--apply", "--yes"])


class HdsCliAliasTests(unittest.TestCase):
    def test_hds_alias_selects_the_openscale_source(self) -> None:
        args = build_parser().parse_args(["--hds", "hds.local", "--once"])
        self.assertEqual(args.openscale, "hds.local")
        self.assertIsNone(args.ble)

    def test_ble_kind_accepts_the_hds_name_and_resolves_it(self) -> None:
        args = build_parser().parse_args(["--ble", "AA:BB:CC:DD:EE:FF", "--ble-kind", "hds"])
        self.assertEqual(args.ble_kind, "hds")
        source = BleSource(args.ble, kind=args.ble_kind)
        self.assertEqual(source.kind, "decent")
        with self.assertRaises(ValueError):
            BleSource(args.ble, kind="bogus")

    def test_hds_flag_drives_the_bridge_from_the_mocked_stream(self) -> None:
        samples = [
            ScaleSample(0.0, 0.0), ScaleSample(0.0, 100.0),
            ScaleSample(2.0, 200.0), ScaleSample(18.0, 400.0),
            ScaleSample(18.0, 600.0), ScaleSample(18.0, 800.0),
        ]
        output = io.StringIO()
        with mock.patch("tools.scale_bridge.iter_openscale", return_value=iter(samples)) as source:
            with contextlib.redirect_stdout(output):
                code = main([
                    "--hds", "hds.local", "--once", "--json",
                    "--baseline-samples", "2", "--min-duration-ms", "200",
                    "--valid-min-ms", "200", "--stable-ms", "200",
                ])
        self.assertEqual(code, 0)
        self.assertEqual(source.call_args.args[0], "hds.local")
        record = json.loads(output.getvalue())
        self.assertEqual(record["event"]["brewWeightMg"], 18000)


class PasswordInputTests(unittest.TestCase):
    def _args(self, **overrides: object):
        args = build_parser().parse_args([
            "--replay", "shot.jsonl", "--grinder", "192.0.2.1",
            "--login-role", "Owner", "--preflight",
        ])
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def test_empty_password_file_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pw")
            Path(path).write_text("\n", encoding="utf-8")
            os.chmod(path, 0o600)
            with self.assertRaises(ValueError):
                _token_for(self._args(password_file=path))

    def test_password_file_mode_and_cli_password_are_warned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pw")
            Path(path).write_text("secret\n", encoding="utf-8")
            os.chmod(path, 0o644)
            stderr = io.StringIO()
            with mock.patch("tools.e64ws_client.login", return_value="tok") as login, \
                    contextlib.redirect_stderr(stderr):
                self.assertEqual(_token_for(self._args(password_file=path)), "tok")
            login.assert_called_once()
            self.assertIn("prefer 600", stderr.getvalue())

            stderr = io.StringIO()
            with mock.patch("tools.e64ws_client.login", return_value="tok"), \
                    contextlib.redirect_stderr(stderr):
                _token_for(self._args(password="secret"))
            self.assertIn("--password", stderr.getvalue())


class TypedStatusStreamTests(unittest.TestCase):
    def test_typed_frames_use_strict_validation(self) -> None:
        from tools.openscale_client import OpenScaleTypedFrame

        class FakeClient:
            def __init__(self) -> None:
                self.frames = [
                    OpenScaleTypedFrame("status", {"weight": 2.5, "timer_ms": 100}),
                    OpenScaleTypedFrame("status", {"weight": True, "ms": 200}),
                    OpenScaleTypedFrame("status", {"weight": 3.0, "ms": -5}),
                    OpenScaleTypedFrame("status", {"grams": 4.0, "timestamp": 300}),
                ]

            def recv_frame(self):
                if not self.frames:
                    raise AssertionError("stream should have been closed")
                return self.frames.pop(0)

            def close(self) -> None:
                pass

        fake = FakeClient()
        with mock.patch("tools.scale_bridge.OpenScaleClient", return_value=fake):
            iterator = _iter_openscale("hds.local")
            samples = [next(iterator), next(iterator)]
            iterator.close()
        self.assertEqual([(s.grams, s.ms) for s in samples], [(2.5, 100.0), (4.0, 300.0)])


if __name__ == "__main__":
    unittest.main()
