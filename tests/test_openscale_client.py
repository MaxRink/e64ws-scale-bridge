"""Tests for the OpenScale/HDS Wi-Fi WebSocket client and frame parser."""

from __future__ import annotations

import json
import sys
import types
import unittest
from unittest import mock

from tools.openscale_client import (
    OpenScaleClient,
    OpenScaleProtocolError,
    OpenScaleSnapshot,
    OpenScaleTypedFrame,
    parse_frame,
)
from tools.scale_bridge import ScaleSample, iter_hds, iter_openscale


class _FakeSocket:
    def __init__(self, frames: tuple[object, ...] = ()) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []
        self.closed = 0
        self.close_error: BaseException | None = None

    def send(self, payload: str) -> None:
        self.sent.append(payload)

    def recv(self) -> str:
        item = self.frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return str(item)

    def close(self) -> None:
        self.closed += 1
        if self.close_error is not None:
            raise self.close_error


class ParseFrameTests(unittest.TestCase):
    def test_untyped_snapshot(self) -> None:
        frame = parse_frame('{"grams": 18.0, "ms": 1234}')
        self.assertIsInstance(frame, OpenScaleSnapshot)
        assert isinstance(frame, OpenScaleSnapshot)
        self.assertEqual(frame.grams, 18.0)
        self.assertEqual(frame.milliseconds, 1234.0)
        self.assertEqual(frame.raw, {"grams": 18.0, "ms": 1234})

    def test_typed_frame(self) -> None:
        frame = parse_frame({"type": "status", "weight": 1.0})
        self.assertIsInstance(frame, OpenScaleTypedFrame)
        assert isinstance(frame, OpenScaleTypedFrame)
        self.assertEqual(frame.frame_type, "status")

    def test_malformed_frames_are_refused(self) -> None:
        bad = [
            "not json",
            "[]",
            '"text"',
            {"grams": 1},
            {"ms": 1},
            {"grams": True, "ms": 1},
            {"grams": "1", "ms": 1},
            {"grams": float("nan"), "ms": 1},
            {"grams": 1, "ms": float("inf")},
            {"grams": 1, "ms": -1},
            {"type": ""},
            {"type": 3},
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(OpenScaleProtocolError):
                    parse_frame(value)
        with self.assertRaises(OpenScaleProtocolError):
            parse_frame('{"grams": NaN, "ms": 1}')


class OpenScaleClientTests(unittest.TestCase):
    def test_url_normalisation(self) -> None:
        self.assertEqual(OpenScaleClient().url, "ws://hds.local/snapshot")
        self.assertEqual(
            OpenScaleClient("hds.local", port=8080).url,
            "ws://hds.local:8080/snapshot",
        )
        self.assertEqual(
            OpenScaleClient("ws://hds.local/weigh").url,
            "ws://hds.local/weigh",
        )
        self.assertEqual(
            OpenScaleClient("http://hds.local:8081/custom").url,
            "ws://hds.local:8081/custom",
        )
        self.assertEqual(
            OpenScaleClient("ws://[::1]:8123/snapshot").url,
            "ws://[::1]:8123/snapshot",
        )
        with self.assertRaises(ValueError):
            OpenScaleClient("wss://hds.local/snapshot")
        with self.assertRaises(ValueError):
            OpenScaleClient("")

    def test_connect_requires_websocket_client(self) -> None:
        client = OpenScaleClient("hds.local")
        real_import = __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "websocket":
                raise ImportError("missing")
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=fake_import):
            with self.assertRaises(OpenScaleProtocolError) as caught:
                client.connect()
        self.assertIn("websocket-client", str(caught.exception))

    def test_safe_command_boundary(self) -> None:
        sock = _FakeSocket()
        client = OpenScaleClient("hds.local", websocket_factory=lambda url, timeout: sock)
        for command in ("status", "battery", "info", "rate 5k", " RATE   10K "):
            client.send_safe(command)
        with self.assertRaises(OpenScaleProtocolError):
            client.send_safe("power off")
        with self.assertRaises(OpenScaleProtocolError):
            client.send_safe("tare")
        client.send_safe("tare", allow_tare=True)
        client.set_rate(2)
        with self.assertRaises(OpenScaleProtocolError):
            client.set_rate(3)
        self.assertEqual(
            sock.sent,
            ["status", "battery", "info", "rate 5k", "rate 10k", "tare", "rate 2k"],
        )
        client.close()
        self.assertEqual(sock.closed, 1)

    def test_send_and_receive_failures_are_wrapped(self) -> None:
        class SendingSocket(_FakeSocket):
            def send(self, payload: str) -> None:
                raise OSError("broken pipe")

        client = OpenScaleClient(
            "hds.local", websocket_factory=lambda url, timeout: SendingSocket()
        )
        with self.assertRaises(OpenScaleProtocolError) as caught:
            client.send_text("status")
        self.assertIn("send failed", str(caught.exception))

        sock = _FakeSocket([OSError("socket closed")])
        client = OpenScaleClient(
            "hds.local", websocket_factory=lambda url, timeout: sock
        )
        with self.assertRaises(OpenScaleProtocolError) as caught:
            client.recv_frame()
        self.assertIn("receive failed", str(caught.exception))

    def test_recv_frame_and_close_errors(self) -> None:
        sock = _FakeSocket([json.dumps({"grams": 1.5, "ms": 20})])
        sock.close_error = OSError("already closed")
        client = OpenScaleClient(
            "hds.local", websocket_factory=lambda url, timeout: sock
        )
        self.assertIsInstance(client.recv_frame(), OpenScaleSnapshot)
        client.close()  # close errors must not mask the caller's own error
        self.assertEqual(client._socket, None)

    def test_context_manager_closes(self) -> None:
        sock = _FakeSocket()
        with OpenScaleClient(
            "hds.local", websocket_factory=lambda url, timeout: sock
        ) as client:
            client.send_safe("status")
        self.assertEqual(sock.closed, 1)


class _FakeClient:
    def __init__(self, frames: list[object]) -> None:
        self.frames = frames
        self.closed = 0

    def recv_frame(self) -> object:
        item = self.frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed += 1


class IterOpenScaleTests(unittest.TestCase):
    def test_snapshot_and_typed_frames_are_yielded_and_bad_ones_skipped(self) -> None:
        fake = _FakeClient([
            OpenScaleSnapshot(2.0, 100.0, {"grams": 2.0, "ms": 100}),
            OpenScaleTypedFrame("status", {"weight": 3.0, "timer_ms": 200}),
            OpenScaleTypedFrame("status", {"grams": 4.0, "timestamp": 300}),
            OpenScaleTypedFrame("status", {"weight": True, "ms": 400}),
            OpenScaleTypedFrame("status", {"weight": 5.0, "ms": -1}),
            OpenScaleTypedFrame("battery", {"level": 90}),
            OpenScaleSnapshot(6.0, 500.0, {"grams": 6.0, "ms": 500}),
        ])
        with mock.patch("tools.scale_bridge.OpenScaleClient", return_value=fake):
            iterator = iter_openscale("hds.local")
            samples = [next(iterator) for _ in range(4)]
            iterator.close()
        self.assertEqual([s.grams for s in samples], [2.0, 3.0, 4.0, 6.0])
        self.assertEqual([s.ms for s in samples], [100.0, 200.0, 300.0, 500.0])
        self.assertEqual(
            [s.source for s in samples],
            ["openscale", "openscale-status", "openscale-status", "openscale"],
        )
        self.assertEqual(fake.closed, 1)

    def test_untyped_malformed_frame_still_raises_protocol_error(self) -> None:
        fake = _FakeClient([OpenScaleProtocolError("frame is not valid JSON")])
        with mock.patch("tools.scale_bridge.OpenScaleClient", return_value=fake):
            iterator = iter_openscale("hds.local")
            with self.assertRaises(OpenScaleProtocolError):
                next(iterator)
        self.assertEqual(fake.closed, 1)

    def test_iter_hds_is_an_alias(self) -> None:
        with mock.patch("tools.scale_bridge.OpenScaleClient") as client_cls:
            fake = _FakeClient([OpenScaleSnapshot(1.0, 10.0, {"grams": 1.0, "ms": 10})])
            client_cls.return_value = fake
            iterator = iter_hds("hds.local", port=9000, timeout=2.0)
            sample = next(iterator)
            iterator.close()
        self.assertEqual(sample, ScaleSample(1.0, 10.0, source="openscale"))
        self.assertEqual(client_cls.call_args.kwargs["port"], 9000)
        self.assertEqual(client_cls.call_args.kwargs["timeout"], 2.0)


if __name__ == "__main__":
    unittest.main()
