"""Tests for the ESP32 gateway HTTP simulator (no radio, no network)."""

from __future__ import annotations

import unittest

import contextlib
import io
import tempfile
from pathlib import Path
from unittest import mock

from tools.esp32_gateway_sim import (
    build_parser,
    main,
    resolve_token,
    source_samples,
    state_payload,
    synthetic_samples,
)
from tools.scale_bridge import ScaleSample, ShotDetector


class Esp32GatewaySimTests(unittest.TestCase):
    def test_synthetic_sequence_produces_a_valid_shot(self) -> None:
        detector = ShotDetector()
        shot = None
        samples = list(synthetic_samples())
        for sample in samples:
            shot = detector.add(sample) or shot
        self.assertIsNotNone(shot)
        self.assertGreaterEqual(shot.duration_ms, 15000)
        self.assertGreaterEqual(shot.mass_g, 17.5)

    def test_payload_phase_and_metrics(self) -> None:
        detector = ShotDetector()
        for sample in synthetic_samples():
            shot = detector.add(sample)
            if shot is not None:
                break
        payload = state_payload(
            detector, 18.0, 18400, flow=1.2, last_shot={"mass_g": 18.0},
            shot_count=1, finishing_until=21400,
        )
        self.assertEqual(payload["phase"], "finishing")
        self.assertEqual(payload["shot_count"], 1)
        self.assertEqual(payload["last_shot"]["mass_g"], 18.0)
        self.assertEqual(payload["source"], "esp32-sim")

    def test_idle_payload(self) -> None:
        payload = state_payload(
            ShotDetector(), 0.0, 100, flow=0.0, last_shot=None,
            shot_count=0, finishing_until=0,
        )
        self.assertEqual(payload["phase"], "idle")
        self.assertIsNone(payload["last_shot"])


class Esp32SourceTests(unittest.TestCase):
    def test_hds_alias_selects_the_live_openscale_source(self) -> None:
        args = build_parser().parse_args(["--hds", "hds.local", "--token", "t"])
        self.assertEqual(args.openscale, "hds.local")
        samples, needs_pacing = source_samples(args)
        self.assertFalse(needs_pacing)
        samples.close()

    def test_sources_are_mutually_exclusive_and_default_is_synthetic(self) -> None:
        default = build_parser().parse_args(["--token", "t"])
        samples, needs_pacing = source_samples(default)
        self.assertTrue(needs_pacing)
        self.assertEqual(next(iter(samples)).source, "esp32-sim")
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["--hds", "hds.local", "--replay", "x"])
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["--hds", "hds.local", "--ble", "AA"])

    def test_token_file_is_read_without_printing_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_text("secret-token\n", encoding="utf-8")
            path.chmod(0o644)
            args = build_parser().parse_args(["--token-file", str(path)])
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(resolve_token(args), "secret-token")
            self.assertIn("prefer 600", stderr.getvalue())
            self.assertNotIn("secret-token", stderr.getvalue())

    def test_token_file_takes_precedence_over_the_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_text("file-token\n", encoding="utf-8")
            path.chmod(0o600)
            with mock.patch.dict(
                "os.environ", {"SCALE_BRIDGE_INGEST_TOKEN": "env-token"}
            ):
                args = build_parser().parse_args(["--token-file", str(path)])
                self.assertEqual(resolve_token(args), "file-token")
                explicit = build_parser().parse_args([
                    "--token", "cli-token", "--token-file", str(path),
                ])
                self.assertEqual(resolve_token(explicit), "cli-token")
                env_only = build_parser().parse_args([])
                self.assertEqual(resolve_token(env_only), "env-token")

    def test_empty_token_file_is_refused_even_with_environment_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_text("\n", encoding="utf-8")
            path.chmod(0o600)
            with mock.patch.dict(
                "os.environ", {"SCALE_BRIDGE_INGEST_TOKEN": "env-token"}
            ):
                args = build_parser().parse_args(["--token-file", str(path)])
                with self.assertRaises(ValueError):
                    resolve_token(args)

    def test_payload_source_is_configurable(self) -> None:
        payload = state_payload(
            ShotDetector(), 0.0, 100, flow=0.0, last_shot=None,
            shot_count=0, finishing_until=0, source="esp32-sim:openscale",
        )
        self.assertEqual(payload["source"], "esp32-sim:openscale")

    def test_main_streams_a_live_hds_source_into_ingest_posts(self) -> None:
        posts = []

        def fake_post(url, token, payload, timeout):
            posts.append((token, payload))

        stderr = io.StringIO()
        stdout = io.StringIO()
        live = [ScaleSample(s.grams, s.ms, source="openscale") for s in synthetic_samples()]
        with mock.patch(
            "tools.esp32_gateway_sim.iter_openscale",
            return_value=iter(live),
        ), mock.patch("tools.esp32_gateway_sim.post", side_effect=fake_post), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = main([
                "--hds", "hds.local", "--token", "tok", "--once",
                "--post-every", "5", "--speed", "0",
            ])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertTrue(posts)
        self.assertEqual(posts[0][0], "tok")
        self.assertEqual(posts[0][1]["source"], "esp32-sim:openscale")
        self.assertTrue(any(p[1]["phase"] == "finishing" for p in posts))

    def test_failure_message_redacts_the_token(self) -> None:
        stderr = io.StringIO()
        live = [ScaleSample(s.grams, s.ms, source="openscale") for s in synthetic_samples()]
        with mock.patch(
            "tools.esp32_gateway_sim.iter_openscale",
            return_value=iter(live),
        ), mock.patch(
            "tools.esp32_gateway_sim.post",
            side_effect=RuntimeError("ingest HTTP 403: token=tok was rejected"),
        ), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(stderr):
            code = main(["--hds", "hds.local", "--token", "tok", "--post-every", "1"])
        self.assertEqual(code, 1)
        self.assertNotIn("tok", stderr.getvalue())
        self.assertIn("<redacted>", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
