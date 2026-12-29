"""Whole-pipeline Python system integration tests (QR, AI rules, ESP32, StreamHub, recorder, best2.pt)."""
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import importlib
import json
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
FIRMWARE_INO = Path(r"C:\Users\LENOVO\Documents\Codex\PBL4_ESP32CAM_19FPS_ALERTS\PBL4_ESP32CAM_19FPS_ALERTS.ino")
TEST_IMAGE_DIR = Path(r"C:\Users\LENOVO\Videos\PBL4-phone-samples\Driver Inattention Detection.v3-v3.yolov11\test\images")
EYE_SAMPLE_OPEN = Path(r"C:\Users\LENOVO\Documents\Codex\PBL4-eye-labeled\Open")
EYE_SAMPLE_CLOSED = Path(r"C:\Users\LENOVO\Documents\Codex\PBL4-eye-labeled\Closed")

SERVICE_KEY = "PBL4_TEST_SERVICE_KEY_2026"
AUDIO_KEY = "pbl4_test_audio_key_2026"
STREAM_KEY = "pbl4_test_stream_key_2026"
SESSION_ID = "0123456789abcdef0123456789abcdef"


def compute_evidence_hmac(service_key: str, session_id: str, driver_id: str, plate: str) -> str:
    payload = f"pbl4-evidence\n{session_id}\n{driver_id}\n{plate}".encode("utf-8")
    return hmac.new(service_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def parse_multipart_form(content_type: str, body: bytes) -> dict[str, bytes | str]:
    match = re.search(r"boundary=([^\s;]+)", content_type or "")
    if not match:
        return {}
    boundary = ("--" + match.group(1)).encode("ascii")
    parsed: dict[str, bytes | str] = {}
    for chunk in body.split(boundary):
        if b"Content-Disposition:" not in chunk:
            continue
        header_end = chunk.find(b"\r\n\r\n")
        if header_end < 0:
            continue
        header_text = chunk[:header_end].decode("utf-8", errors="replace")
        payload = chunk[header_end + 4:]
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        name_match = re.search(r'name="([^"]+)"', header_text)
        if not name_match:
            continue
        key = name_match.group(1)
        if key == "image":
            parsed[key] = payload
        else:
            parsed[key] = payload.decode("utf-8")
    return parsed


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeClock:
    def __init__(self, initial: float = 100.0):
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class _ServerBase:
    def __init__(self, handler_cls, port: int = 0):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), handler_cls)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class SystemEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        cls._saved_modules = dict(sys.modules)

        # Remove mocked AI libs if test_refactor left stale pbl4 bindings in sys.modules.
        cls.cv2 = importlib.import_module("cv2")
        cls.np = importlib.import_module("numpy")
        cls.torch = importlib.import_module("torch")

        order = [
            "pbl4",
            "pbl4.config",
            "pbl4.results",
            "pbl4.alarm",
            "pbl4.driver_identity",
            "pbl4.driver_validation",
            "pbl4.driving_events",
            "pbl4.esp32",
            "pbl4.esp32_alerts",
            "pbl4.display",
            "pbl4.driver_state",
            "pbl4.head_pose",
            "pbl4.eyes",
            "pbl4.mouth",
            "pbl4.profile_turn",
            "pbl4.phone",
            "pbl4.pipeline",
            "pbl4.streaming",
            "pbl4.qr",
            "pbl4.camera",
            "pbl4.unified_model",
            "pbl4.inference",
        ]
        for name in order:
            if name in sys.modules:
                importlib.reload(sys.modules[name])
            else:
                importlib.import_module(name)

        cls.cfg = sys.modules["pbl4.config"]
        cls.camera = sys.modules["pbl4.camera"]
        cls.esp32_alerts = sys.modules["pbl4.esp32_alerts"]
        cls.driver_validation = sys.modules["pbl4.driver_validation"]
        cls.driving_events = sys.modules["pbl4.driving_events"]
        cls.qr_mod = sys.modules["pbl4.qr"]
        cls.head_pose = sys.modules["pbl4.head_pose"]
        cls.phone_mod = sys.modules["pbl4.phone"]
        cls.pipeline_mod = sys.modules["pbl4.pipeline"]
        cls.streaming = sys.modules["pbl4.streaming"]
        cls.display = sys.modules["pbl4.display"]
        cls.inference_mod = sys.modules["pbl4.inference"]

    @classmethod
    def tearDownClass(cls):
        # Restore modules prior to setUpClass so mocked unit tests stay isolated.
        for name in list(sys.modules):
            if name not in cls._saved_modules and name.startswith("pbl4"):
                sys.modules.pop(name, None)
        for name, mod in cls._saved_modules.items():
            if name.startswith("pbl4"):
                sys.modules[name] = mod

    def _make_jpeg(self, bgr_color=(40, 120, 200), size=(64, 48)) -> bytes:
        img = self.np.full((size[1], size[0], 3), bgr_color, dtype=self.np.uint8)
        ok, buf = self.cv2.imencode(".jpg", img)
        self.assertTrue(ok)
        return buf.tobytes()

    def _make_qr_bgr(self, text: str) -> "np.ndarray":
        encoder = self.cv2.QRCodeEncoder.create()
        raw = encoder.encode(text)
        scale = 8
        enlarged = self.cv2.resize(raw, (raw.shape[1] * scale, raw.shape[0] * scale),
                                   interpolation=self.cv2.INTER_NEAREST)
        padded = self.cv2.copyMakeBorder(enlarged, 32, 32, 32, 32,
                                         self.cv2.BORDER_CONSTANT, value=255)
        return self.cv2.cvtColor(padded, self.cv2.COLOR_GRAY2BGR)

    def _project_landmarks(self, yaw: float = 0.0, pitch: float = 0.0, roll: float = 0.0,
                           *, open_eyes: bool = True, width: int = 640, height: int = 480):
        cv2, np, hp = self.cv2, self.np, self.head_pose
        camera_mat = np.array([[width, 0, width / 2], [0, width, height / 2], [0, 0, 1]], dtype=float)
        # Eye corner + lid 3D template aligned around the left/right outer eye corners.
        # FACE_MODEL_POINTS: nose[0], chin[1], left_eye_outer[2], right_eye_outer[3], left_mouth[4], right_mouth[5]
        gap = 12.0 if open_eyes else 2.0
        extra_pts = np.array([
            [-75.0, -170.0, 125.0],       # 133 left inner corner (span ~75 from -150)
            [-112.0, -170.0 - gap, 125.0],  # 159 left top
            [-112.0, -170.0 + gap, 125.0],  # 145 left bottom
            [-105.0, -170.0 - gap, 125.0],  # 160 left top2
            [-105.0, -170.0 + gap, 125.0],  # 144 left bottom2
            [75.0, -170.0, 125.0],        # 362 right inner corner
            [112.0, -170.0 - gap, 125.0],   # 386 right top
            [112.0, -170.0 + gap, 125.0],   # 374 right bottom
            [105.0, -170.0 - gap, 125.0],   # 387 right top2
            [105.0, -170.0 + gap, 125.0],   # 373 right bottom2
            [0.0, -330.0, 125.0],          # 10 forehead
            [-220.0, -60.0, 80.0],         # 234 left cheek
            [220.0, -60.0, 80.0],          # 454 right cheek
        ], dtype=float)
        points = np.vstack((hp.FACE_MODEL_POINTS, extra_pts))
        rvec = np.array([np.radians(pitch), -np.radians(yaw), np.radians(roll)], dtype=float)
        tvec = np.array([0.0, 0.0, 2300.0], dtype=float)
        projected, _ = cv2.projectPoints(points, rvec, tvec, camera_mat, None)
        landmarks = [None] * 468
        indices = (*hp.HEAD_LANDMARK_IDS, 133, 159, 145, 160, 144, 362, 386, 374, 387, 373, 10, 234, 454)
        for index, (x, y) in zip(indices, projected.reshape(-1, 2)):
            landmarks[index] = SimpleNamespace(x=float(x / width), y=float(y / height), z=0.0)
        return landmarks

    def _start_esp32_mock(self):
        frame_a = self._make_jpeg((10, 200, 10))
        frame_b = self._make_jpeg((20, 200, 20))
        frame_c = self._make_jpeg((200, 40, 40))
        state = {
            "alerts": [],
            "rejected_401": 0,
            "stream_connections": 0,
            "all_alerts_event": threading.Event(),
            "lock": threading.Lock(),
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/status":
                    payload = json.dumps({
                        "device": "ESP32-CAM",
                        "alert": "normal",
                        "audio_mode": "mp3_folder",
                        "alert_outputs": {
                            "phone": "led_audio",
                            "drowsy": "led_audio",
                            "inattentive_gaze": "audio",
                            "yawn": "led",
                            "take_a_break": "led_audio",
                        },
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if self.path == "/stream":
                    with state["lock"]:
                        state["stream_connections"] += 1
                        conn_id = state["stream_connections"]
                    boundary = "123456789000000000000987654321"
                    self.send_response(200)
                    self.send_header("Content-Type", f"multipart/x-mixed-replace;boundary={boundary}")
                    self.end_headers()
                    try:
                        if conn_id == 1:
                            # Connection #1 drops after 2 frames to simulate Wi-Fi glitch.
                            for jpg in (frame_a, frame_b):
                                part = (
                                    f"\r\n--{boundary}\r\nContent-Type: image/jpeg\r\n"
                                    f"Content-Length: {len(jpg)}\r\n\r\n"
                                ).encode("ascii") + jpg
                                self.wfile.write(part)
                                self.wfile.flush()
                            return
                        # Connection #2+ streams recovered frames until client disconnects.
                        for _ in range(15):
                            part = (
                                f"\r\n--{boundary}\r\nContent-Type: image/jpeg\r\n"
                                f"Content-Length: {len(frame_c)}\r\n\r\n"
                            ).encode("ascii") + frame_c
                            self.wfile.write(part)
                            self.wfile.flush()
                            time.sleep(0.05)
                    except OSError:
                        return
                    return

                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path.startswith("/alert?type="):
                    key = self.headers.get("X-PBL4-Audio-Key", "")
                    if key != AUDIO_KEY:
                        with state["lock"]:
                            state["rejected_401"] += 1
                        self.send_response(401)
                        self.end_headers()
                        return
                    event_name = self.path.split("type=", 1)[1].split("&", 1)[0]
                    with state["lock"]:
                        state["alerts"].append(event_name)
                        if {"drowsy", "yawn", "take_a_break", "inattentive_gaze", "phone"} <= set(state["alerts"]):
                            state["all_alerts_event"].set()
                    body = b'{"accepted":true}'
                    self.send_response(202)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.send_response(404)
                self.end_headers()

        srv = _ServerBase(Handler)
        self.addCleanup(srv.close)
        return srv, state

    def _start_web_mock(self, *, fail_event_types: set[str] | None = None):
        fail_event_types = fail_event_types or set()
        state = {
            "validated": [],
            "events": [],
            "lock": threading.Lock(),
            "event_received": threading.Event(),
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if self.headers.get("X-PBL4-Service-Key") != SERVICE_KEY:
                    self.send_response(401)
                    self.end_headers()
                    return

                if self.path == "/api/ai-stream/internal/validate-driver":
                    req = json.loads(body.decode("utf-8"))
                    driver_id = (req.get("driverId") or "").strip().upper()
                    if driver_id != "TX-001":
                        self.send_response(404)
                        self.end_headers()
                        return
                    sig = compute_evidence_hmac(SERVICE_KEY, SESSION_ID, "TX-001", "74B-01234")
                    resp = json.dumps({
                        "driverId": "TX-001",
                        "driverName": "Hoang Bao Nguyen",
                        "vehiclePlate": "74B-01234",
                        "sessionId": SESSION_ID,
                        "evidenceSession": sig,
                    }).encode("utf-8")
                    with state["lock"]:
                        state["validated"].append(driver_id)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return

                if self.path == "/api/ai-stream/internal/driving-events":
                    fields = parse_multipart_form(self.headers.get("Content-Type", ""), body)
                    etype = fields.get("eventType")
                    if etype == "__reject422__":
                        self.send_response(422)
                        self.end_headers()
                        return
                    if etype == "__ignore204__":
                        self.send_response(204)
                        self.end_headers()
                        return
                    expected_sig = compute_evidence_hmac(
                        SERVICE_KEY,
                        str(fields.get("sessionId", "")),
                        str(fields.get("driverId", "")),
                        str(fields.get("vehiclePlate", "")),
                    )
                    jpg = fields.get("image", b"")
                    valid_jpg = isinstance(jpg, bytes) and len(jpg) > 4 and jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9"
                    if not (valid_jpg and fields.get("evidenceSession") == expected_sig and etype in ("phone_use", "drowsy", "distracted")):
                        self.send_response(400)
                        self.end_headers()
                        return
                    if etype in fail_event_types:
                        self.send_response(503)
                        self.end_headers()
                        return
                    with state["lock"]:
                        state["events"].append(fields)
                        state["event_received"].set()
                    self.send_response(200)
                    self.end_headers()
                    return

                self.send_response(404)
                self.end_headers()

        srv = _ServerBase(Handler)
        self.addCleanup(srv.close)
        return srv, state

    def test_firmware_esp32_protocol_contract_and_mjpeg_reconnect(self):
        if FIRMWARE_INO.is_file():
            ino_text = FIRMWARE_INO.read_text(encoding="utf-8")
            self.assertIn("X-PBL4-Audio-Key", ino_text)
            self.assertIn('\\"phone\\":\\"led_audio\\"', ino_text)
            self.assertIn('\\"drowsy\\":\\"led_audio\\"', ino_text)
            self.assertIn('\\"inattentive_gaze\\":\\"audio\\"', ino_text)
            self.assertIn('\\"yawn\\":\\"led\\"', ino_text)
            self.assertIn('\\"take_a_break\\":\\"led_audio\\"', ino_text)

        esp_srv, state = self._start_esp32_mock()

        # Verify MJPEG auto-reconnect preserves stream after simulated Wi-Fi drop.
        cap = self.camera.HttpMjpegCapture(f"{esp_srv.base_url}/stream")
        self.addCleanup(cap.release)
        self.assertTrue(cap.isOpened())
        frames_read = 0
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (frames_read < 3 or state["stream_connections"] < 2):
            ok, frm = cap.read()
            if ok and frm is not None:
                frames_read += 1
            else:
                time.sleep(0.05)
        self.assertGreaterEqual(state["stream_connections"], 2)
        self.assertGreaterEqual(frames_read, 3)

        # Verify authenticated alert dispatch for all 5 ESP32 alert types.
        sender = self.esp32_alerts.Esp32AlertSender("127.0.0.1", AUDIO_KEY, port=esp_srv.port)
        self.addCleanup(sender.close)
        now = time.monotonic()
        for kind in ("drowsy", "yawn", "take_a_break", "inattentive_gaze", "phone"):
            self.assertTrue(sender.submit(kind, now))
        self.assertTrue(state["all_alerts_event"].wait(timeout=4.0))
        self.assertEqual(set(state["alerts"]), {"drowsy", "yawn", "take_a_break", "inattentive_gaze", "phone"})

        bad_sender = self.esp32_alerts.Esp32AlertSender("127.0.0.1", "WRONG_KEY", port=esp_srv.port)
        self.addCleanup(bad_sender.close)
        self.assertTrue(bad_sender.submit("drowsy", time.monotonic()))
        wait_until = time.monotonic() + 2.0
        while state["rejected_401"] < 1 and time.monotonic() < wait_until:
            time.sleep(0.05)
        self.assertGreaterEqual(state["rejected_401"], 1)

    def test_qr_decode_validate_hmac_and_recorder_offline_retry_flow(self):
        web_srv, web_state = self._start_web_mock()
        with self.assertRaises(self.driver_validation.DriverValidationError):
            self.driver_validation.validate_driver("TX-001", base_url=web_srv.base_url, service_key="BAD_KEY")

        qr_clock = FakeClock(50.0)
        qr = self.qr_mod.QRIdentity(
            validator=lambda driver_id: self.driver_validation.validate_driver(
                driver_id, base_url=web_srv.base_url, service_key=SERVICE_KEY
            ),
            clock=qr_clock,
        )
        qr_img = self._make_qr_bgr('{"driver_id":"TX-001"}')
        qr.scan(qr_img)
        self.assertEqual(qr.driver_id, "TX-001")
        self.assertEqual(qr.vehicle_plate, "74B-01234")
        self.assertEqual(qr.session_id, SESSION_ID)
        self.assertTrue(qr.driver_qr_visible)

        # Manual clear blocks instant re-activation while QR stays visible, then new presentation works.
        qr.clear()
        self.assertIsNone(qr.driver_id)
        qr.scan(qr_img)
        self.assertIsNone(qr.driver_id)
        qr_clock.advance(2.0)
        qr.scan(self.np.full((120, 120, 3), 255, dtype=self.np.uint8))
        qr.scan(qr_img)
        self.assertEqual(qr.driver_id, "TX-001")

        # Verify offline .pending persistence and automatic upload once Web recovers.
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        closed_port = free_port()
        with patch.object(self.cfg, "BASE_DIR", Path(tmp_dir.name)), \
             patch.dict("os.environ", {"PBL4_SERVICE_TOKEN": SERVICE_KEY, "PBL4_WEB_BASE_URL": f"http://127.0.0.1:{closed_port}"}):
            offline_recorder = self.driving_events.DrivingEventRecorder()
            frame = self.np.full((120, 160, 3), (30, 80, 190), dtype=self.np.uint8)
            sig = compute_evidence_hmac(SERVICE_KEY, SESSION_ID, "TX-001", "74B-01234")
            self.assertTrue(offline_recorder.submit(
                frame, datetime.now(timezone.utc), "TX-001", "74B-01234", SESSION_ID, sig, event_type="drowsy"
            ))
            ev_dir = Path(tmp_dir.name) / "data" / "driving-events"
            deadline = time.monotonic() + 3.0
            pending_files = []
            while time.monotonic() < deadline:
                pending_files = list(ev_dir.glob("*.pending"))
                if pending_files:
                    break
                time.sleep(0.05)
            offline_recorder.close()
            self.assertEqual(len(pending_files), 1)
            self.assertIn(b'name="eventType"\r\n\r\ndrowsy', pending_files[0].read_bytes())

        # Start online recorder pointing to same data dir + active mock Web server.
        with patch.object(self.cfg, "BASE_DIR", Path(tmp_dir.name)), \
             patch.dict("os.environ", {"PBL4_SERVICE_TOKEN": SERVICE_KEY, "PBL4_WEB_BASE_URL": web_srv.base_url}):
            online_recorder = self.driving_events.DrivingEventRecorder()
            self.addCleanup(online_recorder.close)
            sig = compute_evidence_hmac(SERVICE_KEY, SESSION_ID, "TX-001", "74B-01234")
            self.assertTrue(online_recorder.submit(
                frame, datetime.now(timezone.utc), "TX-001", "74B-01234", SESSION_ID, sig, event_type="phone_use"
            ))
            self.assertTrue(online_recorder.submit(
                frame, datetime.now(timezone.utc), "TX-001", "74B-01234", SESSION_ID, sig, event_type="distracted"
            ))
            self.assertTrue(online_recorder.submit(
                frame, datetime.now(timezone.utc), "TX-001", "74B-01234", SESSION_ID, sig, event_type="__reject422__"
            ))
            self.assertTrue(online_recorder.submit(
                frame, datetime.now(timezone.utc), "TX-001", "74B-01234", SESSION_ID, sig, event_type="__ignore204__"
            ))
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with web_state["lock"]:
                    got_types = {e["eventType"] for e in web_state["events"]}
                rejected = list((Path(tmp_dir.name) / "data" / "driving-events").glob("*.rejected"))
                pending = list((Path(tmp_dir.name) / "data" / "driving-events").glob("*.pending"))
                if got_types >= {"drowsy", "phone_use", "distracted"} and len(rejected) == 1 and not pending:
                    break
                time.sleep(0.05)

            self.assertEqual(got_types, {"drowsy", "phone_use", "distracted"})
            self.assertEqual(len(list((Path(tmp_dir.name) / "data" / "driving-events").glob("*.rejected"))), 1)
            self.assertEqual(list((Path(tmp_dir.name) / "data" / "driving-events").glob("*.pending")), [])

    def test_full_seven_scenario_pipeline_streamhub_alerts_and_events(self):
        esp_srv, esp_state = self._start_esp32_mock()
        web_srv, web_state = self._start_web_mock()
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)

        clock = FakeClock(1000.0)
        calibrated_flag = threading.Event()
        stream_hub = self.streaming.StreamHub(jpeg_quality=75, max_fps=30, max_frame_age=2.0, clock=clock)
        self.addCleanup(stream_hub.close)
        stream_server = self.streaming.StreamServer(
            stream_hub, host="127.0.0.1", port=0, api_key=STREAM_KEY,
            trigger_calibrate=lambda sid=None: (calibrated_flag.set(), True)[1],
        )
        stream_server.start()
        self.addCleanup(stream_server.close)

        alerts = self.esp32_alerts.Esp32AlertSender("127.0.0.1", AUDIO_KEY, port=esp_srv.port)
        self.addCleanup(alerts.close)

        with patch.object(self.cfg, "BASE_DIR", Path(tmp_dir.name)), \
             patch.dict("os.environ", {"PBL4_SERVICE_TOKEN": SERVICE_KEY, "PBL4_WEB_BASE_URL": web_srv.base_url}):
            recorder = self.driving_events.DrivingEventRecorder()
            self.addCleanup(recorder.close)

            # Controlled FaceMesh + eye/yawn predictions running through REAL FacePipeline + PhoneUseDetector.
            eye_state = {"label": "Open", "conf": 0.95}
            mesh_state = {"landmarks": self._project_landmarks(yaw=0.0, open_eyes=True), "detected": True}

            class FakeMesh:
                def process(self, rgb):
                    if not mesh_state["detected"]:
                        return SimpleNamespace(multi_face_landmarks=[])
                    return SimpleNamespace(multi_face_landmarks=[SimpleNamespace(landmark=mesh_state["landmarks"])])

                def close(self):
                    pass

            class StubEngine:
                names = {0: "cigarette", 1: "closed_eyes", 2: "drink_or_food", 3: "hand_near_head",
                         4: "inattentive_gaze", 5: "open_mouth", 6: "phone"}

                def predict_eyes(self, crops):
                    return [(eye_state["label"], eye_state["conf"]) for _ in crops]

            engine = StubEngine()
            with patch.object(self.pipeline_mod.mp.solutions.face_mesh, "FaceMesh", return_value=FakeMesh()):
                pipeline = self.pipeline_mod.FacePipeline(640, engine)
            self.addCleanup(pipeline.close)
            phone_detector = self.phone_mod.PhoneUseDetector(engine, infer_every=1, required_hits=2)

            frame_blank = self.np.zeros((480, 640, 3), dtype=self.np.uint8)
            qr = self.qr_mod.QRIdentity(
                validator=lambda did: self.driver_validation.validate_driver(
                    did, base_url=web_srv.base_url, service_key=SERVICE_KEY
                ),
                clock=clock,
            )

            # 1) Scenario: Quet QR
            qr.scan(self._make_qr_bgr("TX-001"))
            self.assertEqual(qr.driver_id, "TX-001")
            stream_hub.set_identity(qr.driver_id, qr.driver_name, qr.session_id)
            phone_detector.clear_history(wait_for_qr_phone=True)

            # Auto-calibrate frontal gaze (~1.2s steady frames)
            for _ in range(12):
                clock.advance(0.12)
                result, state, _ = pipeline.process(frame_blank.copy(), clock(), ("no_yawn", 0.99))
            self.assertIsNotNone(pipeline.head.baseline_yaw)
            self.assertEqual(state, "ACTIVE")

            # Publish web overlay frame & verify StreamServer HTTP endpoints
            web_img = frame_blank.copy()
            self.display.draw_web_frame(web_img, result, driver_state=state)
            self.assertTrue(stream_hub.publish(web_img, qr.driver_id, qr.session_id))
            deadline = time.monotonic() + 2.0
            while not stream_hub.status()["ready"] and time.monotonic() < deadline:
                time.sleep(0.02)
            req = Request(f"http://127.0.0.1:{stream_server.port}/frame/TX-001?session_id={SESSION_ID}",
                          headers={"X-AI-Stream-Key": STREAM_KEY})
            with urlopen(req, timeout=2) as resp:
                self.assertEqual(resp.status, 200)
                snap = resp.read()
                self.assertTrue(snap.startswith(b"\xff\xd8") and snap.endswith(b"\xff\xd9"))

            def send_evidence(etype: str):
                recorder.submit(frame_blank, datetime.now(timezone.utc), qr.driver_id,
                                qr.vehicle_plate, qr.session_id, qr.evidence_session, event_type=etype)

            # 2) Scenario: Buon ngu (closed eyes + low EAR >= 1.5s)
            eye_state = {"label": "Closed", "conf": 0.96}
            mesh_state["landmarks"] = self._project_landmarks(yaw=0.0, open_eyes=False)
            drowsy_confirmed = False
            for _ in range(10):
                clock.advance(0.25)
                result, state, _ = pipeline.process(frame_blank.copy(), clock(), ("no_yawn", 0.98))
                if result.eyes_closed is True and result.eye_closed_duration >= self.cfg.CLOSED_EYES_SECONDS:
                    drowsy_confirmed = True
            self.assertTrue(drowsy_confirmed)
            self.assertEqual(state, "DROWSY")
            self.assertTrue(alerts.submit("drowsy", time.monotonic()))
            send_evidence("drowsy")

            # Recover open eyes
            eye_state = {"label": "Open", "conf": 0.96}
            mesh_state["landmarks"] = self._project_landmarks(yaw=0.0, open_eyes=True)
            clock.advance(0.25)
            result, state, _ = pipeline.process(frame_blank.copy(), clock(), ("no_yawn", 0.98))
            self.assertEqual(state, "ACTIVE")

            # 3) Scenario: Ngap (3 completed yawns >= 2.5s within 5 min -> TAKE A BREAK, NO DB record)
            yawn_alerts_sent = 0
            for _ in range(3):
                for _ in range(10):
                    clock.advance(0.35)
                    result, state, _ = pipeline.process(frame_blank.copy(), clock(), ("yawn", 0.92))
                    if result.yawn_confirmed:
                        self.assertTrue(alerts.submit("yawn", time.monotonic()))
                        yawn_alerts_sent += 1
                for _ in range(3):
                    clock.advance(0.35)
                    result, state, _ = pipeline.process(frame_blank.copy(), clock(), ("no_yawn", 0.96))
            self.assertEqual(yawn_alerts_sent, 3)
            self.assertGreater(pipeline.mouth.break_reminder_until, clock())
            self.assertIn("TAKE A BREAK", state)
            self.assertTrue(alerts.submit("take_a_break", time.monotonic()))

            # 4) Scenario: Mat tap trung (22-28 deg cheat deadzone >= 5s AND >= 28 deg head turn)
            mesh_state["landmarks"] = self._project_landmarks(yaw=24.0, open_eyes=True)
            unmonitored_triggered = False
            for _ in range(20):
                clock.advance(0.35)
                result, state, _ = pipeline.process(frame_blank.copy(), clock(), ("no_yawn", 0.95))
                if getattr(result, "unmonitored_distracted", False):
                    unmonitored_triggered = True
            self.assertTrue(unmonitored_triggered)
            self.assertEqual(state, "DISTRACTED GAZE")
            self.assertTrue(alerts.submit("inattentive_gaze", time.monotonic()))
            send_evidence("distracted")

            # Recover straight then test full >= 28 deg head turn
            mesh_state["landmarks"] = self._project_landmarks(yaw=0.0, open_eyes=True)
            for _ in range(4):
                clock.advance(0.25)
                pipeline.process(frame_blank.copy(), clock(), ("no_yawn", 0.95))
            mesh_state["landmarks"] = self._project_landmarks(yaw=35.0, open_eyes=True)
            turn_confirmed = False
            for _ in range(20):
                clock.advance(0.35)
                result, state, _ = pipeline.process(frame_blank.copy(), clock(), ("no_yawn", 0.95))
                if result.head_turn_reliable and result.turn_duration >= self.cfg.DISTRACTED_SECONDS:
                    turn_confirmed = True
            self.assertTrue(turn_confirmed)

            # 5) Scenario: Dien thoai (QR gate -> clear >= 1s -> phone >= 1.5s)
            phone_box = self.torch.tensor([[100.0, 120.0, 180.0, 260.0, 0.92, 6.0]])
            with patch.object(self.phone_mod, "_yolo11_nms", return_value=[phone_box]):
                # Clear QR gate cleanly
                for _ in range(4):
                    clock.advance(0.4)
                    with patch.object(self.phone_mod, "_yolo11_nms", return_value=[self.torch.zeros((0, 6))]):
                        phone_detector.update(frame_blank, None, (1.0, 0, 0), clock(), driver_qr_visible=False)
                self.assertFalse(phone_detector.waiting_for_qr_phone)

                confirmed_phone = False
                for _ in range(6):
                    clock.advance(0.4)
                    if phone_detector.update(frame_blank, None, (1.0, 0, 0), clock(), driver_qr_visible=False):
                        confirmed_phone = True
            self.assertTrue(confirmed_phone)
            self.assertTrue(alerts.submit("phone", time.monotonic()))
            send_evidence("phone_use")

            # 7) Scenario: Web remote calibrate + stale camera dropout preserves QR session & recovers
            cal_req = Request(
                f"http://127.0.0.1:{stream_server.port}/calibrate?session_id={SESSION_ID}",
                data=b"",
                headers={"X-AI-Stream-Key": STREAM_KEY},
                method="POST",
            )
            with urlopen(cal_req, timeout=2) as resp:
                self.assertEqual(resp.status, 200)
            self.assertTrue(calibrated_flag.is_set())

            clock.advance(5.0)
            stale_status = stream_hub.status()
            self.assertEqual(stale_status["driver_id"], "TX-001")
            self.assertEqual(stale_status["session_id"], SESSION_ID)
            self.assertFalse(stale_status["ready"])

            # Camera recovers -> StreamHub resumes without re-scanning QR
            self.assertTrue(stream_hub.publish(web_img, "TX-001", SESSION_ID))
            deadline = time.monotonic() + 2.0
            while not stream_hub.status()["ready"] and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(stream_hub.status()["ready"])

            # Wait for async ESP32 alerts & Web evidence delivery to finish cleanly.
            self.assertTrue(esp_state["all_alerts_event"].wait(timeout=4.0))
            deadline = time.monotonic() + 5.0
            delivered_types = set()
            while time.monotonic() < deadline:
                with web_state["lock"]:
                    delivered_types = {e["eventType"] for e in web_state["events"]}
                if delivered_types == {"drowsy", "distracted", "phone_use"}:
                    break
                time.sleep(0.05)

            self.assertEqual(delivered_types, {"drowsy", "distracted", "phone_use"})
            self.assertEqual(set(esp_state["alerts"]), {"drowsy", "yawn", "take_a_break", "inattentive_gaze", "phone"})

    def test_real_best2_checkpoint_unified_inference_smoke(self):
        model_path = self.cfg.MODEL_PATH
        if not model_path.is_file():
            self.skipTest(f"Model checkpoint missing: {model_path}")

        engine = self.inference_mod.UnifiedInference(model_path)
        self.assertEqual(len(engine.names), 7)

        scene_img = None
        if TEST_IMAGE_DIR.is_dir():
            sample = next((p for p in sorted(TEST_IMAGE_DIR.iterdir()) if p.suffix.lower() in (".jpg", ".jpeg", ".png")), None)
            if sample is not None:
                scene_img = self.cv2.imread(str(sample))
        if scene_img is None:
            scene_img = self.np.zeros((480, 640, 3), dtype=self.np.uint8)

        preds, yawn_pred, geometry = engine.predict_scene(scene_img)
        self.assertIsNotNone(preds)
        self.assertIn(yawn_pred[0], ("no_yawn", "yawn"))
        self.assertTrue(0.0 <= yawn_pred[1] <= 1.0)
        self.assertEqual(len(geometry), 3)
        mouth_mod = sys.modules["pbl4.mouth"]
        om_conf = mouth_mod.extract_open_mouth_confidence(preds, engine.names)
        self.assertTrue(0.0 <= om_conf <= 1.0)
        fake_det = self.torch.zeros((1, 11, 20), dtype=self.torch.float32)
        fake_det[0, 9, 1] = 0.78  # class 5 == open_mouth
        self.assertAlmostEqual(mouth_mod.extract_open_mouth_confidence(fake_det, engine.names), 0.78, places=4)

        eye_crops = []
        for folder in (EYE_SAMPLE_OPEN, EYE_SAMPLE_CLOSED):
            crop = None
            if folder.is_dir():
                p = next((f for f in sorted(folder.iterdir()) if f.suffix.lower() in (".jpg", ".jpeg", ".png")), None)
                if p is not None:
                    crop = self.cv2.imread(str(p))
            if crop is None:
                crop = self.np.full((64, 64, 3), 120, dtype=self.np.uint8)
            eye_crops.append(crop)

        eye_preds = engine.predict_eyes(eye_crops)
        self.assertEqual(len(eye_preds), 2)
        for label, conf in eye_preds:
            self.assertIn(label, ("Open", "Closed"))
            self.assertTrue(0.0 <= conf <= 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
