"""Identity isolation and bounded transport tests, no camera/model needed."""
import importlib.util
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pbl4 import config as cfg
from pbl4.streaming import StreamHub, StreamServer, StreamUnavailable, _encode_jpeg, create_app


class Frame:
    def __init__(self, value):
        self.value = value

    def copy(self):
        return Frame(self.value)


def eventually(predicate):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.002)
    raise AssertionError("Timed out waiting for encoder")


class StreamHubTests(unittest.TestCase):
    def make_hub(self, **kwargs):
        options = {"max_fps": 1000, "encoder": lambda frame, quality: frame.value.encode()}
        options.update(kwargs)
        hub = StreamHub(**options)
        self.addCleanup(hub.close)
        return hub

    def test_web_encoder_keeps_qvga_and_fits_larger_frames_without_stretching(self):
        cv2 = MagicMock(INTER_AREA=3, IMWRITE_JPEG_QUALITY=1)
        cv2.imencode.return_value = (True, MagicMock(tobytes=lambda: b"jpeg"))
        small = SimpleNamespace(shape=(240, 320, 3))
        large = SimpleNamespace(shape=(720, 1280, 3))
        with patch.dict(sys.modules, {"cv2": cv2}):
            with patch.multiple(cfg, WEB_STREAM_MAX_WIDTH=640, WEB_STREAM_MAX_HEIGHT=480):
                self.assertEqual(_encode_jpeg(small, 80), b"jpeg")
                cv2.resize.assert_not_called()
                cv2.imencode.assert_called_with(".jpg", small, [1, 80])

                self.assertEqual(_encode_jpeg(large, 80), b"jpeg")
                cv2.resize.assert_called_once_with(large, (640, 360), interpolation=3)
                cv2.imencode.assert_called_with(".jpg", cv2.resize.return_value, [1, 80])

    def test_no_frame_without_identity_and_freshness_expires(self):
        now = [10.0]
        hub = self.make_hub(clock=lambda: now[0])
        self.assertFalse(hub.publish(Frame("private"), "TX-001", "session1"))
        self.assertFalse(hub.status()["ready"])
        with self.assertRaises(StreamUnavailable) as error:
            hub.frame("TX-001", "session1")
        self.assertEqual(error.exception.status_code, 409)
        hub.set_identity("TX-001", "Driver 1", "session1")
        hub.publish(Frame("one"), "TX-001", "session1")
        eventually(lambda: hub.status()["ready"])
        self.assertEqual(hub.frame("TX-001", "session1")[0], b"one")
        now[0] = 12.1
        self.assertFalse(hub.status()["ready"])
        with self.assertRaises(StreamUnavailable) as error:
            hub.frame("TX-001", "session1")
        self.assertEqual(error.exception.status_code, 503)

    def test_identity_change_during_encoding_discards_previous_driver(self):
        entered, release = threading.Event(), threading.Event()
        def encode(frame, quality):
            if frame.value == "old":
                entered.set()
                release.wait(2)
            return frame.value.encode()
        hub = self.make_hub(encoder=encode)
        self.addCleanup(release.set)
        hub.set_identity("TX-001", "One", "s1")
        hub.publish(Frame("old"), "TX-001", "s1")
        self.assertTrue(entered.wait(2))
        hub.set_identity("TX-002", "Two", "s2")
        self.assertFalse(hub.status()["ready"])
        release.set()
        hub.publish(Frame("new"), "TX-002", "s2")
        eventually(lambda: hub.status()["ready"])
        self.assertEqual(hub.frame("TX-002", "s2")[0], b"new")
        with self.assertRaises(StreamUnavailable):
            hub.frame("TX-001", "s1")

    def test_only_latest_pending_frame_and_copy_ownership(self):
        entered, release = threading.Event(), threading.Event()
        encoded = []
        def encode(frame, quality):
            encoded.append(frame.value)
            if frame.value == "1":
                entered.set()
                release.wait(2)
            return frame.value.encode()
        hub = self.make_hub(encoder=encode)
        self.addCleanup(release.set)
        hub.set_identity("TX-001", "One", "s1")
        hub.publish(Frame("1"), "TX-001", "s1")
        self.assertTrue(entered.wait(2))
        hub.publish(Frame("2"), "TX-001", "s1")
        frame = Frame("3")
        hub.publish(frame, "TX-001", "s1")
        frame.value = "mutated"
        release.set()
        eventually(lambda: encoded == ["1", "3"])
        eventually(lambda: hub.status()["ready"] and hub.frame("TX-001", "s1")[0] == b"3")

    def test_same_driver_new_session_and_clear_revoke_old_frame(self):
        hub = self.make_hub()
        hub.set_identity("TX-001", "One", "s1")
        hub.publish(Frame("one"), "TX-001", "s1")
        eventually(lambda: hub.status()["ready"])
        hub.set_identity("TX-001", "One", "s2")
        self.assertFalse(hub.status()["ready"])
        self.assertFalse(hub.publish(Frame("stale"), "TX-001", "s1"))
        with self.assertRaises(StreamUnavailable):
            hub.frame("TX-001", "s1")
        hub.clear()
        self.assertIsNone(hub.status()["driver_id"])
        self.assertFalse(hub.publish(Frame("stale"), "TX-001", "s2"))

    def test_encoder_error_never_leaks_or_blocks_shutdown(self):
        attempted = threading.Event()
        def encode(frame, quality):
            attempted.set()
            raise ValueError("bad image")
        hub = self.make_hub(encoder=encode)
        hub.set_identity("TX-001", "One", "s1")
        hub.publish(Frame("invalid"), "TX-001", "s1")
        self.assertTrue(attempted.wait(2))
        self.assertFalse(hub.status()["ready"])
        hub.close()
        self.assertFalse(hub._thread.is_alive())

    def test_nonloopback_server_requires_key(self):
        with self.assertRaisesRegex(ValueError, "service key"):
            StreamServer(None, host="0.0.0.0")
        StreamServer(None, host="127.0.0.1")
        StreamServer(None, host="0.0.0.0", api_key="test-key")


HAS_API = importlib.util.find_spec("fastapi") is not None and importlib.util.find_spec("httpx") is not None


@unittest.skipUnless(HAS_API, "Install fastapi/httpx to test HTTP endpoints")
class StreamApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.hub = StreamHub(max_fps=1000, encoder=lambda frame, quality: b"jpeg")
        self.addCleanup(self.hub.close)
        self.calls = []
        self.client = TestClient(create_app(
            self.hub,
            api_key="secret",
            trigger_calibrate=lambda session_id=None: (
                self.calls.append(session_id) or (session_id is None or self.hub.status()["session_id"] == session_id)
            ),
        ))
        self.addCleanup(self.client.close)
        self.headers = {"X-AI-Stream-Key": "secret"}

    def test_authorization_and_identity_bound_snapshot(self):
        self.assertEqual(self.client.get("/status").status_code, 401)
        self.assertEqual(self.client.get("/status?api_key=secret").status_code, 401)
        status = self.client.get("/status", headers=self.headers)
        self.assertFalse(status.json()["ready"])
        self.assertEqual(self.client.get("/frame/TX-001?session_id=s1", headers=self.headers).status_code, 409)
        self.hub.set_identity("TX-001", "One", "s1")
        self.assertEqual(self.client.get("/frame/TX-001?session_id=s1", headers=self.headers).status_code, 503)
        self.hub.publish(Frame("one"), "TX-001", "s1")
        eventually(lambda: self.hub.status()["ready"])
        frame = self.client.get("/frame/TX-001?session_id=s1", headers=self.headers)
        self.assertEqual(frame.status_code, 200)
        self.assertEqual(frame.headers["content-type"], "image/jpeg")
        self.assertIn("no-store", frame.headers["cache-control"])
        self.assertEqual(frame.content, b"jpeg")
        self.assertEqual(self.client.get("/frame/TX-002?session_id=s1", headers=self.headers).status_code, 409)
        self.hub.clear()
        self.assertEqual(self.client.get("/frame/TX-001?session_id=s1", headers=self.headers).status_code, 409)

    def test_calibrate_endpoint_validates_key_and_session(self):
        self.assertEqual(self.client.post("/calibrate").status_code, 401)
        self.assertEqual(self.client.post("/calibrate?session_id=stale", headers=self.headers).status_code, 409)
        self.hub.set_identity("TX-001", "One", "s1")
        ok = self.client.post("/calibrate?session_id=s1", headers=self.headers)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json(), {"requested": True})
        self.assertEqual(self.calls[-1], "s1")

    @unittest.skipUnless(importlib.util.find_spec("uvicorn") is not None, "Install uvicorn for server lifecycle test")
    def test_real_http_stream_stops_on_identity_change_and_port_conflict_fails(self):
        import httpx

        self.hub.set_identity("TX-001", "One", "s1")
        self.hub.publish(Frame("one"), "TX-001", "s1")
        eventually(lambda: self.hub.status()["ready"])
        server = StreamServer(self.hub, port=0, api_key="secret").start()
        self.addCleanup(server.close)
        base = f"http://127.0.0.1:{server.port}"
        with httpx.Client(base_url=base, headers=self.headers, timeout=2, trust_env=False) as client:
            self.assertTrue(client.get("/status").json()["ready"])
            with client.stream("GET", "/stream/TX-001?session_id=s1") as response:
                self.assertEqual(response.status_code, 200)
                self.assertIn("multipart/x-mixed-replace", response.headers["content-type"])
                chunks = response.iter_bytes()
                self.assertIn(b"Content-Type: image/jpeg", next(chunks))
                self.hub.set_identity("TX-002", "Two", "s2")
                with self.assertRaises(StopIteration):
                    next(chunks)
            conflict = StreamServer(self.hub, port=server.port)
            with self.assertRaises(OSError):
                conflict.start()
        server.close()
        self.assertFalse(server._thread.is_alive())

    @unittest.skipUnless(importlib.util.find_spec("uvicorn") is not None, "Install uvicorn")
    def test_existing_mjpeg_viewers_resume_after_stale_frame_without_new_qr(self):
        import httpx

        clock = [0.0]
        hub = StreamHub(max_fps=40, clock=lambda: clock[0], encoder=lambda frame, quality: frame.value.encode())
        self.addCleanup(hub.close)
        hub.set_identity("TX-001", "One", "same-session")
        hub.publish(Frame("before"), "TX-001", "same-session")
        eventually(lambda: hub.status()["ready"])
        server = StreamServer(hub, port=0).start()
        self.addCleanup(server.close)
        url = f"http://127.0.0.1:{server.port}/stream/TX-001?session_id=same-session"
        with httpx.stream("GET", url, timeout=2, trust_env=False) as first, \
                httpx.stream("GET", url, timeout=2, trust_env=False) as second:
            readers = [first.iter_bytes(), second.iter_bytes()]
            for reader in readers:
                self.assertIn(b"before", next(reader))
            clock[0] = 3.0
            self.assertFalse(hub.status()["ready"])
            time.sleep(0.12)  # Give both open generators time to observe the stale frame.
            hub.publish(Frame("after"), "TX-001", "same-session")
            for reader in readers:
                self.assertIn(b"after", next(reader))
            self.assertEqual(hub.status()["session_id"], "same-session")


if __name__ == "__main__":
    unittest.main()
