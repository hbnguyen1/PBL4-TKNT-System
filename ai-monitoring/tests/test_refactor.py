"""Behavior/lifecycle regression tests using fake AI libraries and cameras.

These deliberately do not claim to validate model inference or real OpenCV/MediaPipe.
Run with: python -m unittest discover -s tests -v
"""
import ast
import contextlib
import importlib
import io
import math
from pathlib import Path
import random
import statistics
import subprocess
import sys
import textwrap
import types
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]


class FakeFrame:
    shape = (480, 640, 3)
    size = 480 * 640 * 3

    def copy(self):
        return FakeFrame()


def fake_libraries():
    numpy = MagicMock()
    numpy.ndarray = FakeFrame
    numpy.float64 = float
    numpy.array.side_effect = lambda value, **kwargs: value
    numpy.asarray.side_effect = lambda value: list(value)
    numpy.median.side_effect = statistics.median
    numpy.std.side_effect = statistics.pstdev
    numpy.mean.side_effect = statistics.mean
    numpy.hypot.side_effect = math.hypot
    cv2 = MagicMock()
    cv2.error = RuntimeError
    cv2.cvtColor.side_effect = lambda frame, *_: frame
    cv2.resize.side_effect = lambda frame, *args, **kwargs: frame
    torch = MagicMock()
    torch.nn.Module = type("FakeModule", (), {})
    return {
        "numpy": numpy, "cv2": cv2, "torch": torch,
        "torch.nn": torch.nn, "torch.nn.functional": torch.nn.functional,
        "torchvision": MagicMock(), "mediapipe": MagicMock(), "ultralytics": MagicMock(),
        "ultralytics.nn": MagicMock(), "ultralytics.nn.tasks": MagicMock(),
    }


def setUpModule():
    global dependencies, dependency_patch, cfg, head_module, eye_module, mouth_module
    global state_module, camera_module, pipeline_module, app_module, FrameResult
    dependencies = fake_libraries()
    dependency_patch = patch.dict(sys.modules, dependencies)
    dependency_patch.start()
    cfg = importlib.import_module("pbl4.config")
    head_module = importlib.import_module("pbl4.head_pose")
    eye_module = importlib.import_module("pbl4.eyes")
    mouth_module = importlib.import_module("pbl4.mouth")
    state_module = importlib.import_module("pbl4.driver_state")
    camera_module = importlib.import_module("pbl4.camera")
    pipeline_module = importlib.import_module("pbl4.pipeline")
    app_module = importlib.import_module("pbl4.application")
    FrameResult = importlib.import_module("pbl4.results").FrameResult


def tearDownModule():
    dependency_patch.stop()


class RefactorTests(unittest.TestCase):
    def test_qr_phone_is_ignored_until_consecutive_clear_samples_then_detects_new_use(self):
        phone_module = importlib.import_module("pbl4.phone")
        detector = phone_module.PhoneUseDetector(types.SimpleNamespace(
            names={0: "phone"}), infer_every=1)
        detector.clear_history(wait_for_qr_phone=True)
        phone_row = MagicMock()
        phone_row.tolist.return_value = [10, 10, 40, 50, 0.95, 0]
        detections = MagicMock()
        rows = detections.detach.return_value.cpu.return_value.numpy

        def sample(now, *boxes, qr_visible=False):
            detections.__len__.return_value = len(boxes)
            rows.return_value = boxes
            return detector.update(FakeFrame(), None, (1, 0, 0), now,
                                   driver_qr_visible=qr_visible)

        with patch.object(phone_module, "_yolo11_nms", return_value=[detections]), \
             patch.object(phone_module.np, "clip", side_effect=lambda n, low, high: max(low, min(high, n))):
            self.assertFalse(sample(0.0, phone_row, qr_visible=True))
            self.assertFalse(sample(0.5, phone_row, qr_visible=True))
            for now in (1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0):
                self.assertFalse(sample(now, phone_row))
            self.assertTrue(detector.waiting_for_qr_phone)
            self.assertNotIn("PHONE USE", detector.active_alerts())

            # A single missed detection, a visible QR, and a gap in samples do not arm it.
            sample(4.5)
            sample(5.0, phone_row)
            sample(5.5, qr_visible=True)
            sample(6.0)
            sample(7.5)
            sample(8.0)
            self.assertTrue(detector.waiting_for_qr_phone)
            self.assertEqual(detector.debug_status(7.5)[:2], ("QR_WAIT", False))
            sample(8.5)
            self.assertFalse(detector.waiting_for_qr_phone)
            self.assertEqual(detector.debug_status(8.5)[:2], ("NOT_DETECTED", False))
            for now in (9.0, 9.5, 10.0):
                self.assertFalse(sample(now, phone_row))
                self.assertEqual(detector.debug_status(now)[:2], ("HOLD", True))
            self.assertTrue(sample(10.5, phone_row))
            self.assertEqual(detector.debug_status(10.5)[:2], ("CONFIRMED", True))

            # Seeing the active QR again clears an old alert even on an unsampled frame.
            detector.infer_every = 100
            self.assertFalse(sample(10.6, phone_row, qr_visible=True))
            self.assertTrue(detector.waiting_for_qr_phone)
            self.assertNotIn("PHONE USE", detector.active_alerts())

    def test_qr_visibility_refreshes_for_the_same_driver_and_expires(self):
        qr_module = importlib.import_module("pbl4.qr")
        validator = MagicMock(return_value={"driverId": "TX-001", "vehiclePlate": "51A-12345"})
        clock = [0.0]
        qr = qr_module.QRIdentity(validator=validator, clock=lambda: clock[0])
        qr.qr_detector.detectAndDecode.return_value = ("TX-001", None, None)
        qr.scan(FakeFrame())
        self.assertTrue(qr.driver_qr_visible)

        clock[0] = cfg.QR_SCAN_INTERVAL_SECONDS
        qr.scan(FakeFrame())
        validator.assert_called_once_with("TX-001")
        clock[0] = 2.5 * cfg.QR_SCAN_INTERVAL_SECONDS
        self.assertTrue(qr.driver_qr_visible)

        qr.qr_detector.detectAndDecode.return_value = ("other QR", None, None)
        qr.scan(FakeFrame())
        clock[0] = 3.5 * cfg.QR_SCAN_INTERVAL_SECONDS
        self.assertFalse(qr.driver_qr_visible)
        qr.clear()
        self.assertFalse(qr.driver_qr_visible)

        offline = MagicMock(side_effect=qr_module.DriverValidationError("Web offline"))
        qr_off = qr_module.QRIdentity(validator=offline, clock=lambda: clock[0])
        qr_off.qr_detector.detectAndDecode.return_value = ("TX-001", None, None)
        qr_off.scan(FakeFrame())
        self.assertFalse(qr_off.driver_qr_visible)
        self.assertTrue(qr_off.qr_scanning_visible)
        qr_off.qr_detector.detectAndDecode.return_value = ("", None, None)
        clock[0] += 1.6
        qr_off.scan(FakeFrame())
        self.assertFalse(qr_off.qr_scanning_visible)

    def test_phone_threshold_passes_through_to_scene_filter(self):
        phone_module = importlib.import_module("pbl4.phone")
        inference = types.SimpleNamespace(names={0: "hand_near_head", 1: "phone"})
        predictions = object()
        for threshold in (0.15, 0.30, 0.80):
            with self.subTest(threshold=threshold):
                detector = phone_module.PhoneUseDetector(inference, conf=threshold, infer_every=1)
                with patch.object(phone_module, "_yolo11_nms", return_value=[]) as filter_boxes:
                    detector.update(FakeFrame(), predictions, (1, 0, 0), 0.0)
                filter_boxes.assert_called_once_with(
                    predictions, phone_class=1, phone_confidence=threshold, num_classes=2,
                )

    def test_phone_alert_requires_phone_for_duration_and_restarts_after_missing_samples(self):
        phone_module = importlib.import_module("pbl4.phone")
        detector = phone_module.PhoneUseDetector(types.SimpleNamespace(names={0: "phone", 1: "hand_near_head"}),
                                                 infer_every=1)
        phone_row, hand_row = MagicMock(), MagicMock()
        phone_row.tolist.return_value = [10, 10, 40, 50, 0.95, 0]
        hand_row.tolist.return_value = [10, 10, 40, 50, 0.95, 1]
        detections = MagicMock()
        detections.__len__.return_value = 1
        rows = detections.detach.return_value.cpu.return_value.numpy

        def update_at(timestamp, row):
            rows.return_value = [row]
            return detector.update(FakeFrame(), None, (1, 0, 0), timestamp)

        with patch.object(phone_module, "_yolo11_nms", return_value=[detections]), \
             patch.object(phone_module.np, "clip", side_effect=lambda n, low, high: max(low, min(high, n))):
            for timestamp in (0.0, 0.5, 1.0, 1.5):
                self.assertFalse(update_at(timestamp, hand_row))
            for timestamp in (2.0, 2.5, 3.0):
                self.assertFalse(update_at(timestamp, phone_row))
            self.assertTrue(update_at(3.5, phone_row))
            self.assertIn("PHONE USE", detector.active_alerts())
            self.assertFalse(update_at(5.0, phone_row))
            self.assertFalse(update_at(5.5, hand_row))
            self.assertFalse(update_at(6.0, phone_row))
            detector.clear_history()
            self.assertIsNone(detector.last_phone_seen_at)
            self.assertNotIn("PHONE USE", detector.active_alerts())

    def test_phone_confirmation_tolerates_one_brief_miss_and_requires_a_fresh_hit(self):
        phone_module = importlib.import_module("pbl4.phone")
        detector = phone_module.PhoneUseDetector(types.SimpleNamespace(names={0: "phone"}), infer_every=1)
        phone_box = (10, 10, 40, 50, 0.95, "phone")

        with patch.object(detector, "_read_boxes", side_effect=lambda raw, *args: [phone_box] if raw else []):
            def sample(timestamp, present):
                return detector.update(FakeFrame(), present, (1, 0, 0), timestamp)

            for now in (0.0, 0.3, 0.6):
                self.assertFalse(sample(now, True))
            self.assertFalse(sample(0.9, False))
            self.assertFalse(sample(1.2, True))
            self.assertTrue(sample(1.5, True))
            self.assertFalse(sample(1.8, False))
            self.assertFalse(sample(2.1, False))
            self.assertFalse(sample(2.4, True))
            self.assertEqual(detector.phone_since, 2.4)

    def test_bright_retry_cannot_confirm_alone_or_bypass_qr(self):
        phone_module = importlib.import_module("pbl4.phone")
        geometry = (1, 0, 0)
        predict_bright = MagicMock(return_value=("bright", None, geometry))
        detector = phone_module.PhoneUseDetector(types.SimpleNamespace(names={0: "phone"}),
                                                 infer_every=1, bright_predict=predict_bright)
        phone_box = (10, 10, 40, 50, 0.85, "phone")
        non_phone_box = (20, 20, 60, 70, 0.90, "open_mouth")

        def read_boxes(predictions, *args):
            if predictions == "bright":
                return [phone_box, non_phone_box]
            return [phone_box] if predictions == "original" else []

        with patch.object(detector, "_read_boxes", side_effect=read_boxes):
            detector.update(FakeFrame(), None, geometry, 0.0, driver_qr_visible=True)
            predict_bright.assert_not_called()
            detector.clear_history()
            for now in (0.0, 0.5, 1.0, 1.5):
                self.assertFalse(detector.update(FakeFrame(), None, geometry, now))
            self.assertEqual(detector.cached_boxes, [phone_box])
            self.assertTrue(detector.update(FakeFrame(), "original", geometry, 2.0))
            self.assertEqual(predict_bright.call_count, 4)

    def test_mirror_retry_reuses_phone_rule_and_respects_qr_gate(self):
        phone_module = importlib.import_module("pbl4.phone")
        geometry = (1, 0, 0)
        predict_mirror = MagicMock(return_value=("mirror", None, geometry))
        detector = phone_module.PhoneUseDetector(
            types.SimpleNamespace(names={0: "phone"}),
            infer_every=1, mirror_predict=predict_mirror,
        )
        phone_box = (10, 20, 40, 60, 0.9, "phone")

        def read_boxes(predictions, geometry, width, height, *, mirrored=False):
            return [phone_box] if predictions in ("mirror", "phone") else []

        with patch.object(detector, "_read_boxes", side_effect=read_boxes):
            raw = FakeFrame()
            self.assertFalse(detector.update(raw, "phone", geometry, 0.0))
            predict_mirror.assert_not_called()
            for now in (0.5, 1.0):
                self.assertFalse(detector.update(raw, "empty", geometry, now))
            self.assertTrue(detector.update(raw, "empty", geometry, 1.5))
            self.assertEqual(predict_mirror.call_count, 3)
            self.assertFalse(detector.update(raw, "empty", geometry, 2.0, driver_qr_visible=True))
            self.assertEqual(predict_mirror.call_count, 3)
            for now in (2.5, 3.0, 3.5, 4.0):
                self.assertFalse(detector.update(raw, "empty", geometry, now))
            self.assertTrue(detector.waiting_for_qr_phone)

    def test_phone_boxes_drop_removed_classes_and_map_mirrored_phone_back(self):
        phone_module = importlib.import_module("pbl4.phone")
        names = {0: "phone", 1: "cigarette", 2: "drink_or_food", 3: "hand_near_head"}
        detector = phone_module.PhoneUseDetector(types.SimpleNamespace(names=names))
        rows = []
        for class_id in names:
            row = MagicMock()
            row.tolist.return_value = [20, 40, 80, 120, 0.95, class_id]
            rows.append(row)
        detections = MagicMock()
        detections.__len__.return_value = len(rows)
        detections.detach.return_value.cpu.return_value.numpy.return_value = rows

        with patch.object(phone_module, "_yolo11_nms", return_value=[detections]), \
             patch.object(phone_module.np, "clip", side_effect=lambda value, low, high: max(low, min(high, value))):
            self.assertFalse(detector.update(FakeFrame(), None, (2, 0, 0), 0.0))
            self.assertEqual([box[5] for box in detector.cached_boxes], ["phone", "hand_near_head"])
            self.assertEqual(detector.active_alerts(), [])
            self.assertEqual(detector._read_boxes(None, (2, 0, 0), 640, 480, mirrored=True),
                             [(599, 20, 629, 60, 0.95, "phone")])

    def test_local_preview_shows_phone_alongside_driver_state(self):
        display = importlib.import_module("pbl4.display")
        for phone_status in ("PHONE HOLD", "PHONE USE", "QR WAIT"):
            result = FrameResult(eyes_closed=False, phone_status=phone_status)
            with self.subTest(phone_status=phone_status), patch.object(display, "draw_label") as label:
                display.draw_preview(FakeFrame(), 30.0, result, state="ACTIVE")
                texts = [call.args[1] for call in label.call_args_list]
                self.assertEqual(texts, ["FPS: 30.0", "Eyes: OPEN", f"STATE: ACTIVE | {phone_status}"])
                if phone_status == "PHONE USE":
                    self.assertEqual(label.call_args.args[3], (0, 0, 255))
        cal_result = FrameResult(eyes_closed=False, head_status="CALIBRATE - LOOK STRAIGHT")
        with patch.object(display, "draw_label") as label:
            display.draw_preview(FakeFrame(), 30.0, cal_result, state="ACTIVE")
            self.assertEqual(label.call_args_list[-1].args[1], "STATE: ACTIVE | CAL WAIT")

    def test_web_frame_draws_only_eye_boxes_without_text_overlays(self):
        display = importlib.import_module("pbl4.display")
        result = FrameResult(
            eyes_closed=False,
            left_result=("Open", 0.91),
            right_result=("Open", 0.88),
            left_eye_box=(10, 20, 40, 35),
            right_eye_box=(60, 20, 90, 35),
        )
        with patch.object(display.cv2, "rectangle") as rect, patch.object(display, "draw_label") as label:
            display.draw_web_frame(FakeFrame(), result)
            self.assertEqual(rect.call_count, 2)
            label.assert_not_called()
            closed_result = FrameResult(
                eyes_closed=True,
                left_eye_box=(10, 20, 40, 35),
                right_eye_box=(60, 20, 90, 35),
            )
            rect.reset_mock()
            display.draw_web_frame(FakeFrame(), closed_result)
            self.assertEqual([call.args[3] for call in rect.call_args_list], [(0, 0, 255), (0, 0, 255)])

    def test_mjpeg_reconnect_recovers_a_split_jpeg_and_counts_timeout(self):
        import threading
        import time

        first, second = MagicMock(), MagicMock()
        first.__enter__.return_value = first
        second.__enter__.return_value = second
        first.read1.side_effect = TimeoutError("simulated socket timeout")
        received = iter((b"garbage\xff", b"\xd8image\xff\xd9"))
        stop = threading.Event()

        def read_chunk(_):
            chunk = next(received, None)
            if chunk is not None:
                return chunk
            stop.wait(3)
            return b""

        second.read1.side_effect = read_chunk
        with patch('urllib.request.build_opener') as build, \
             patch.object(camera_module.cv2, 'imdecode', return_value=FakeFrame()):
            build.return_value.open.side_effect = [first, second]
            capture = camera_module.HttpMjpegCapture('http://127.0.0.1:81/stream')
            try:
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    ok, _ = capture.read()
                    if ok:
                        break
                self.assertTrue(ok)
                self.assertFalse(capture.read()[0])
                self.assertEqual(capture.stats()['connections'], 2)
                self.assertEqual(capture.stats()['timeouts'], 1)
                self.assertEqual(capture.stats()['frames'], 1)
                first.__exit__.assert_called_once()
            finally:
                capture.stop_event.set()
                stop.set()
                capture.release()
            self.assertFalse(capture.worker.is_alive())

    def test_latest_worker_drops_backlog_and_propagates_errors(self):
        import threading
        from pbl4.realtime import LatestWorker
        entered, release = threading.Event(), threading.Event()
        completed = threading.Event()
        processed = []

        def process(item):
            processed.append(item)
            if item == 1:
                entered.set()
                release.wait(2)
            if item == 3:
                completed.set()
            return item

        worker = LatestWorker(process)
        try:
            worker.submit(1)
            self.assertTrue(entered.wait(2))
            worker.submit(2)
            worker.submit(3)
            release.set()
            self.assertTrue(completed.wait(2))
        finally:
            release.set()
            worker.close()
        self.assertEqual(processed, [1, 3])
        self.assertEqual(worker.snapshot(), 3)
        self.assertFalse(worker.thread.is_alive())

        def fail(item):
            raise ValueError('broken inference')
        worker = LatestWorker(fail)
        worker.submit(1)
        worker.thread.join(2)
        with self.assertRaisesRegex(RuntimeError, 'Inference worker failed'):
            worker.snapshot()
        worker.close()

    def setUp(self):
        self.engine = MagicMock()
        self.engine.predict_scene.return_value = (MagicMock(), ("no_yawn", 0.9), (1.0, 0, 0))
        model_patch = patch.object(app_module, "UnifiedInference", return_value=self.engine)
        self.model_factory = model_patch.start()
        self.addCleanup(model_patch.stop)
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def test_main_import_and_help_without_ai_dependencies(self):
        result = subprocess.run(
            [sys.executable, "-c", "import main,sys; assert 'cv2' not in sys.modules; assert 'torch' not in sys.modules"],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([sys.executable, str(ROOT / "main.py"), "--help"],
                                cwd=ROOT.parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--camera", result.stdout)

    def test_all_new_modules_import_without_hardware_side_effects(self):
        cv2 = dependencies["cv2"]
        capture_before, imshow_before = cv2.VideoCapture, cv2.imshow
        with patch.object(cv2, "VideoCapture", side_effect=AssertionError("camera at import")) as capture:
            for path in sorted((ROOT / "pbl4").glob("*.py")):
                importlib.import_module("pbl4." + path.stem)
            self.assertIs(cv2.VideoCapture, capture)
            capture.assert_not_called()
        self.assertIs(cv2.VideoCapture, capture_before)
        self.assertIs(cv2.imshow, imshow_before)

    def test_model_paths_independent_of_current_directory(self):
        self.assertEqual(cfg.BASE_DIR, ROOT)
        self.assertTrue(cfg.MODEL_PATH.is_file())
        self.assertEqual(cfg.MODEL_PATH.name, "best2.pt")
        self.assertTrue(cfg.MODEL_PATH.with_name("best.pt").is_file())

    def test_turn_state_matches_original_for_both_directions(self):
        original = ast.parse((ROOT / "legacy/main_integrated_v3_phone_test.py").read_text(encoding="utf-8"))
        function = next(n for n in original.body if isinstance(n, ast.FunctionDef) and n.name == "update_turn_state")
        namespace = {name: getattr(cfg, name) for name in dir(cfg) if name.isupper()}
        names = ["turn_direction", "turn_start_time", "turn_candidate", "turn_candidate_since", "straight_candidate_since"]
        head = head_module.HeadPoseMonitor()
        namespace.update({name: getattr(head, name) for name in names})
        exec(compile(ast.Module(body=[function], type_ignores=[]), "original_turn", "exec"), namespace)
        yaw_values = [0] * 5 + [35] * 15 + [23] * 5 + [0] * 10 + [-40] * 20 + [0] * 10
        yaw_values += random.Random(31).choices([-45, -29, -18, 0, 18, 29, 45], k=200)
        for index, yaw in enumerate(yaw_values):
            now = index * 0.1
            head.update_turn_state(yaw, now)
            namespace["update_turn_state"](yaw, now)
            self.assertEqual({n: getattr(head, n) for n in names}, {n: namespace[n] for n in names})

    def test_driver_states_match_original_combinations(self):
        source = (ROOT / "legacy/main_integrated_v3_phone_test.py").read_text(encoding="utf-8")
        start = source.index("        yawn_active = time.monotonic() < recent_yawn_until")
        end = source.index("        # PERFORMANCE", start)
        body = textwrap.dedent(source[start:end])
        original = compile(body, "original_driver_state", "exec")
        rng = random.Random(19)
        head = head_module.HeadPoseMonitor()
        mouth = mouth_module.MouthMonitor()
        for _ in range(400):
            now = 10.0
            result = FrameResult(
                face_detected=rng.choice([False, True]),
                pose_valid=rng.choice([False, True]),
                eye_closed_duration=rng.choice([0.0, 0.49, 0.5, 1.0, 1.5, 2.5]),
                mouth_duration=rng.choice([0.0, 1.49, 2.5, 3.0, 5.0]),
                eyes_status=rng.choice(["TRACKING", "SKIP - HEAD TURNED", "SKIP - HEAD TILT", "ROI UNAVAILABLE"]),
                relative_yaw=rng.choice([None, 0, 21, 35]),
                left_result=rng.choice([None, ("Open", 0.9)]),
            )
            head.baseline_yaw = rng.choice([None, 0.0])
            head.pose_missing_since = rng.choice([None, 8.0, 9.5])
            head.turn_direction = rng.choice(["STRAIGHT", "LEFT", "RIGHT"])
            head.turn_start_time = rng.choice([None, 7.0, 9.5])
            head.turn_candidate = rng.choice([None, "LEFT", "RIGHT"])
            head.turn_candidate_since = rng.choice([None, 9.8])
            mouth.recent_yawn_until = rng.choice([0.0, 12.0])
            namespace = {n: getattr(cfg, n) for n in dir(cfg) if n.isupper()}
            namespace.update(vars(head))
            namespace.update(vars(result))
            namespace.update(vars(mouth))
            # The retired mouth-to-DROWSY branch is intentionally disabled in the reference.
            namespace.update(now=now, time=types.SimpleNamespace(monotonic=lambda: now),
                             PROLONGED_MOUTH_SECONDS=float("inf"))
            exec(original, namespace)
            actual = state_module.classify_driver(result, head, mouth, now)
            self.assertEqual(actual, namespace["driver_state"])

    def test_calibration_accepts_stable_samples_and_rejects_unstable(self):
        head = head_module.HeadPoseMonitor()
        head.calibrate()
        self.assertIsNone(head.baseline_yaw)
        for _ in range(cfg.MIN_CALIBRATION_SAMPLES):
            head.calibration_yaw_history.append(2.0)
            head.calibration_pitch_history.append(3.0)
            head.calibration_roll_history.append(-1.0)
        head.calibrate()
        self.assertEqual((head.baseline_yaw, head.baseline_pitch, head.baseline_roll), (2.0, 3.0, -1.0))
        head.calibration_yaw_history.clear()
        head.calibration_yaw_history.extend([-30, 30] * 10)
        head.calibrate()
        self.assertEqual(head.baseline_yaw, 2.0)

    def test_auto_calibration_locks_steady_angled_camera_and_recalibrates(self):
        head = head_module.HeadPoseMonitor()
        with patch.object(head_module, "estimate_head_pose") as pose:
            pose.return_value = (12.0, -4.0, 2.0, [])
            for step in range(9):
                result = FrameResult(face_detected=True)
                head.update(FakeFrame(), [], result, step * 0.1, allow_auto_calibrate=True)
                self.assertIsNone(head.baseline_yaw)
                self.assertEqual(result.head_status, "CALIBRATE - LOOK STRAIGHT")

            # A head shake resets stability instead of locking a bad angle.
            for idx, yaw in enumerate((12.0, 26.0, -4.0, 12.0), start=9):
                pose.return_value = (yaw, -4.0, 2.0, [])
                head.update(FakeFrame(), [], FrameResult(face_detected=True), idx * 0.1, allow_auto_calibrate=True)
            self.assertIsNone(head.baseline_yaw)

            # A steady 1.1s forward gaze locks onto the off-center camera mounting (+12 deg).
            pose.return_value = (12.0, -4.0, 2.0, [])
            for idx in range(15):
                at = 2.0 + idx * 0.1
                result = FrameResult(face_detected=True)
                head.update(FakeFrame(), [], result, at, allow_auto_calibrate=True)
            self.assertTrue(head.auto_calibrated)
            self.assertAlmostEqual(head.baseline_yaw, 12.0)
            self.assertAlmostEqual(head.baseline_pitch, -4.0)
            self.assertEqual(result.head_status, "LOOKING STRAIGHT")
            self.assertAlmostEqual(result.relative_yaw, 0.0)

            # Turns are measured relative to the +12 deg baseline, not raw 0 deg.
            pose.return_value = (-10.0, -4.0, 2.0, [])  # -22 deg relative (below 28 deg threshold)
            head.update(FakeFrame(), [], FrameResult(face_detected=True), 4.0)
            self.assertEqual(head.turn_direction, "STRAIGHT")
            pose.return_value = (42.0, -4.0, 2.0, [])   # +30 deg relative (exceeds 28 deg threshold)
            for at in (4.2, 4.4, 4.6, 4.8, 5.0):
                turn_res = FrameResult(face_detected=True)
                head.update(FakeFrame(), [], turn_res, at)
            self.assertEqual(head.turn_direction, "RIGHT")

    def test_pipeline_auto_calibration_waits_for_qr_and_supports_recalibrate(self):
        with patch.object(pipeline_module, "EyeMonitor"):
            pipeline = pipeline_module.FacePipeline(640, self.engine)
        pipeline.face_mesh = MagicMock()
        landmarks = [types.SimpleNamespace(x=0.5, y=0.5)] * 468
        pipeline.face_mesh.process.return_value = types.SimpleNamespace(
            multi_face_landmarks=[types.SimpleNamespace(landmark=landmarks)]
        )
        with patch.object(head_module, "estimate_head_pose", return_value=(10.0, 0.0, 0.0, [])), \
             patch.object(pipeline.profile, "observe", return_value=(None, False)), \
             patch.object(pipeline.profile, "calibrate") as profile_cal:
            pipeline.auto_calibration_enabled = False
            for idx in range(15):
                pipeline.process(FakeFrame(), idx * 0.1, ("no_yawn", 0.9))
            self.assertIsNone(pipeline.head.baseline_yaw)
            profile_cal.assert_not_called()

            pipeline.auto_calibration_enabled = True
            for idx in range(15):
                pipeline.process(FakeFrame(), 2.0 + idx * 0.1, ("no_yawn", 0.9))
            self.assertAlmostEqual(pipeline.head.baseline_yaw, 10.0)
            profile_cal.assert_called()

            pipeline.head.calibration_yaw_history.clear()
            self.assertFalse(pipeline.recalibrate())
            self.assertIsNone(pipeline.head.baseline_yaw)
            for idx in range(15):
                pipeline.process(FakeFrame(), 5.0 + idx * 0.1, ("no_yawn", 0.9))
            self.assertAlmostEqual(pipeline.head.baseline_yaw, 10.0)

    def test_head_pose_gates_eyes_when_turned(self):
        head = head_module.HeadPoseMonitor()
        head.baseline_yaw = head.baseline_pitch = head.baseline_roll = 0.0
        with patch.object(head_module, "estimate_head_pose", return_value=(35, 0, 0, [])):
            first = FrameResult(face_detected=True)
            head.update(FakeFrame(), [], first, 1.0)
            self.assertFalse(first.eye_tracking_allowed)
            result = FrameResult(face_detected=True)
            head.update(FakeFrame(), [], result, 1.4)
            self.assertEqual(result.head_status, "TURN RIGHT")
        self.assertAlmostEqual(head_module.angle_difference(-179, 179), 2)

    def test_tracking_loss_holds_then_clears_turn(self):
        head = head_module.HeadPoseMonitor()
        head.turn_direction, head.turn_start_time = "RIGHT", 1.0
        head.mark_missing(4.0)
        result = FrameResult()
        head.expire_missing(result, 4.5)
        self.assertEqual(head.turn_direction, "RIGHT")
        head.expire_missing(result, 5.5)
        self.assertEqual(head.turn_direction, "STRAIGHT")
        self.assertIsNone(head.turn_start_time)

    def test_a_frontal_sample_cannot_confirm_a_turn_from_stale_smoothed_yaw(self):
        head = head_module.HeadPoseMonitor()
        head.baseline_yaw = head.baseline_pitch = head.baseline_roll = 0.0
        with patch.object(head_module, "estimate_head_pose") as pose:
            pose.return_value = (40, 0, 0, [])
            for at in (0.0, 0.10, 0.20):
                head.update(FakeFrame(), [], FrameResult(face_detected=True), at)
            pose.return_value = (0, 0, 0, [])
            result = FrameResult(face_detected=True)
            head.update(FakeFrame(), [], result, 0.40)
        self.assertEqual(result.relative_yaw, 40)
        self.assertEqual(head.turn_direction, "STRAIGHT")
        self.assertIsNone(head.turn_candidate)

    def test_head_turn_alarm_needs_five_seconds_and_a_fresh_pose_in_the_same_direction(self):
        for direction, yaw in (("LEFT", -40), ("RIGHT", 40)):
            with self.subTest(direction=direction), patch.object(head_module, "estimate_head_pose") as pose:
                head = head_module.HeadPoseMonitor()
                head.baseline_yaw = head.baseline_pitch = head.baseline_roll = 0.0

                def update(at, measured_yaw):
                    pose.return_value = None if measured_yaw is None else (measured_yaw, 0, 0, [])
                    result = FrameResult(face_detected=True)
                    head.update(FakeFrame(), [], result, at)
                    return result

                for at in (0.0, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0):
                    update(at, yaw)
                before = update(5.49, yaw)
                self.assertEqual(before.head_status, f"TURN {direction}")
                self.assertLess(before.turn_duration, 5)
                due = update(5.50, yaw)
                self.assertEqual(due.turn_duration, 5)
                self.assertTrue(due.head_turn_reliable)
                self.assertEqual(due.head_status, f"DISTRACTED - {direction}")
                self.assertFalse(update(5.55, -yaw).head_turn_reliable)
                self.assertFalse(update(5.60, None).head_turn_reliable)
                reacquired = update(7.10, yaw)
                self.assertEqual(reacquired.head_status, f"TURNING {direction}")
                self.assertEqual(reacquired.turn_duration, 0)

    def test_profile_continues_the_same_turn_and_timer_across_pose_recovery(self):
        for direction, yaw in (("LEFT", -40), ("RIGHT", 40)):
            with self.subTest(direction=direction), patch.object(
                head_module, "estimate_head_pose", return_value=(yaw, 0, 0, [])
            ):
                head = head_module.HeadPoseMonitor()
                head.baseline_yaw = head.baseline_pitch = head.baseline_roll = 0.0
                for at in (0.0, 0.5, 1.0):
                    head.update(FakeFrame(), [], FrameResult(face_detected=True), at)
                self.assertEqual(head.turn_start_time, 0.5)
                for at in (2.0, 3.0, 4.0, 5.0, 5.49):
                    result = FrameResult()
                    head.update_profile(direction, result, at)
                    self.assertEqual(result.head_status, f"TURN {direction}")
                    self.assertLess(result.turn_duration, cfg.DISTRACTED_SECONDS)
                result = FrameResult()
                head.update_profile(direction, result, 5.50)
                self.assertEqual(result.turn_duration, cfg.DISTRACTED_SECONDS)
                self.assertTrue(result.head_turn_reliable)
                self.assertFalse(result.pose_valid)
                self.assertFalse(result.eye_tracking_allowed)
                self.assertIsNone(result.head_yaw)
                result = FrameResult(face_detected=True)
                head.update(FakeFrame(), [], result, 5.6)
                self.assertEqual(head.turn_start_time, 0.5)
                self.assertTrue(result.head_turn_reliable)
                for at in (5.75, 6.20):
                    result = FrameResult()
                    head.update_profile("STRAIGHT", result, at)
                    self.assertFalse(result.head_turn_reliable)
                self.assertIsNone(head.turn_start_time)

    def test_profile_calibrates_and_ignores_ambiguous_unrelated_or_stale_faces(self):
        from pbl4.profile_turn import FACE_BOUNDS_LANDMARKS, FaceProfileTracker

        tracker = FaceProfileTracker()
        tracker.detector = MagicMock()
        landmarks = [types.SimpleNamespace(x=0.0, y=0.0)] * 468
        for index, (x, y) in zip(
            FACE_BOUNDS_LANDMARKS, ((.50, .25), (.40, .40), (.50, .70), (.36, .45), (.56, .40), (.64, .45))
        ):
            landmarks[index] = types.SimpleNamespace(x=x, y=y)

        def face(xmin, offset, confidence=.95):
            width = .30
            middle = xmin + width / 2
            bounds = types.SimpleNamespace(xmin=xmin, ymin=.25, width=width, height=.45)
            points = [types.SimpleNamespace(x=x) for x in (middle - .06, middle + .06, middle + offset * width)]
            return types.SimpleNamespace(score=[confidence], location_data=types.SimpleNamespace(
                relative_bounding_box=bounds, relative_keypoints=points))

        def detect(*faces):
            tracker.detector.process.return_value = types.SimpleNamespace(detections=faces)

        detect(face(.35, .02))
        for at in (0.0, 0.25, 0.50, 0.75):
            self.assertEqual(tracker.observe(FakeFrame(), landmarks, (0, 0, 0, []), at), (None, False))
        tracker.calibrate()
        self.assertAlmostEqual(tracker.reference_offset, .02)

        for faces in ((face(.68, -.22),), (face(.35, -.22, .55),),
                      (face(.35, -.22), face(.38, +.23))):
            detect(*faces)
            self.assertEqual(tracker.observe(FakeFrame(), None, None, .80), (None, False))
        detect(face(.30, -.22))
        self.assertEqual(tracker.observe(FakeFrame(), None, None, .90), ("LEFT", True))
        detect()
        self.assertEqual(tracker.observe(FakeFrame(), None, None, 1.05), (None, True))
        self.assertEqual(tracker.observe(FakeFrame(), None, None, 2.40), (None, False))

    def test_eye_timer_resets_on_open_or_untrusted_pose(self):
        eyes = eye_module.EyeMonitor.__new__(eye_module.EyeMonitor)
        eyes.reset()
        eyes.inference = MagicMock()
        head = head_module.HeadPoseMonitor()
        head.baseline_yaw = 0
        with patch.object(eye_module, "get_eye_roi", return_value=(FakeFrame(), (1, 1, 20, 20))), \
             patch.object(eye_module, "eye_aspect_ratio", return_value=0.12), \
             patch.object(eyes.inference, "predict_eyes", return_value=[("Closed", 0.9)] * 2) as predict:
            for now in (1.0, 1.6):
                result = FrameResult(eye_tracking_allowed=True, pose_valid=True)
                eyes.update(FakeFrame(), [], head, result, now)
            self.assertAlmostEqual(result.eye_closed_duration, 0.6)
            self.assertEqual(result.left_eye_box, (1, 1, 20, 20))
            self.assertEqual(result.right_eye_box, (1, 1, 20, 20))
            predict.return_value = [("Open", 0.9)] * 2
            eyes.update(FakeFrame(), [], head, FrameResult(eye_tracking_allowed=True), 1.7)
            self.assertIsNone(eyes.closed_since)
            eyes.closed_since = 1.0
            result = FrameResult(pose_valid=True, relative_yaw=35)
            eyes.update(FakeFrame(), [], head, result, 2.0)
            self.assertIsNone(eyes.closed_since)
            self.assertEqual(result.eyes_status, "SKIP - HEAD TURNED")
            self.assertIsNone(result.eyes_closed)

            predict.return_value = [("Closed", 0.9)] * 2
            for now in (3.0, 3.9, 5.1):
                result = FrameResult(eye_tracking_allowed=True, pose_valid=True)
                eyes.update(FakeFrame(), [], head, result, now)
            self.assertTrue(result.eyes_closed)
            self.assertEqual(result.eye_closed_duration, 0)
            for now in (5.9, 6.7):
                result = FrameResult(eye_tracking_allowed=True, pose_valid=True)
                eyes.update(FakeFrame(), [], head, result, now)
            self.assertGreaterEqual(result.eye_closed_duration, cfg.CLOSED_EYES_SECONDS)

    def test_eye_aspect_ratio_uses_pixel_distance_and_rejects_invalid_points(self):
        for height, width in ((480, 640), (320, 240)):
            with self.subTest(height=height, width=width):
                frame = types.SimpleNamespace(shape=(height, width, 3))
                points = [(20, 50), (60, 50), (40, 46), (40, 54), (30, 46), (30, 54)]
                landmarks = [types.SimpleNamespace(x=x / width, y=y / height) for x, y in points]
                indices = tuple(range(6))
                self.assertAlmostEqual(eye_module.eye_aspect_ratio(frame, landmarks, indices), 0.20)
                self.assertIsNone(eye_module.eye_aspect_ratio(frame, landmarks[:5], indices))
                landmarks[1] = landmarks[0]
                self.assertIsNone(eye_module.eye_aspect_ratio(frame, landmarks, indices))
                landmarks[1] = types.SimpleNamespace(x=float('nan'), y=0.5)
                self.assertIsNone(eye_module.eye_aspect_ratio(frame, landmarks, indices))

    def test_lid_disagreement_and_tracking_loss_interrupt_closed_timer(self):
        inference = MagicMock()
        eyes = eye_module.EyeMonitor(inference)
        head = head_module.HeadPoseMonitor()
        head.baseline_yaw = 0

        def sample(now, label, left_ear, right_ear):
            inference.predict_eyes.return_value = [(label, 0.99)] * 2
            result = FrameResult(eye_tracking_allowed=True, pose_valid=True)
            with patch.object(eye_module, "eye_aspect_ratio", side_effect=[left_ear, right_ear]):
                eyes.update(FakeFrame(), [], head, result, now)
            return result

        with patch.object(eye_module, "get_eye_roi", return_value=(FakeFrame(), (1, 1, 20, 20))):
            for now in (0.0, 0.1, 0.2):
                self.assertIs(sample(now, "Open", 0.34, 0.32).eyes_closed, False)

            self.assertIs(sample(0.5, "Closed", 0.25, 0.25).eyes_closed, True)
            self.assertEqual(sample(1.0, "Closed", 0.25, 0.25).eye_closed_duration, 0.5)
            disagree = sample(1.2, "Closed", 0.25, 0.31)
            self.assertIsNone(disagree.eyes_closed)
            self.assertEqual(disagree.eye_closed_duration, 0.0)
            self.assertEqual(sample(1.4, "Closed", 0.25, 0.25).eye_closed_duration, 0.0)

            missing = sample(1.6, "Closed", 0.25, None)
            self.assertIsNone(missing.eyes_closed)
            self.assertEqual(missing.eye_closed_duration, 0.0)
            eyes.mark_missing()
            for now in (2.0, 2.5, 3.0, 3.5):
                result = sample(now, "Closed", 0.25, 0.25)
            self.assertIs(result.eyes_closed, True)
            self.assertEqual(result.eye_closed_duration, cfg.CLOSED_EYES_SECONDS)
            eyes.reset()
            self.assertIsNone(sample(4.0, "Closed", 0.25, 0.25).eyes_closed)

    def test_drowsiness_alarm_uses_the_existing_wav_asynchronously(self):
        from pbl4 import alarm

        sound = MagicMock(SND_FILENAME=1, SND_ASYNC=2, SND_NODEFAULT=4, SND_ALIAS=8)
        with patch.dict(sys.modules, {"winsound": sound}):
            alarm.play_drowsy_alarm()
            sound.PlaySound.assert_called_once_with(str(cfg.BASE_DIR / "alarm.wav"), 7)
            sound.PlaySound.reset_mock(side_effect=True)
            sound.PlaySound.side_effect = [RuntimeError("WAV unavailable"), None]
            alarm.play_drowsy_alarm()
            self.assertEqual(sound.PlaySound.call_count, 2)
            sound.PlaySound.assert_called_with("SystemExclamation", 10)

    def test_head_turn_alarm_uses_the_windows_attention_sound_asynchronously(self):
        from pbl4 import alarm

        sound = MagicMock(SND_ASYNC=2, SND_ALIAS=8)
        with patch.dict(sys.modules, {"winsound": sound}):
            alarm.play_head_turn_alarm()
        sound.PlaySound.assert_called_once_with("SystemExclamation", 10)

    def test_realtime_dispatches_fresh_alerts_and_records_violations(self):
        from pbl4 import driving_events, realtime, streaming

        class MarkedFrame(FakeFrame):
            def __init__(self, index, marks=()):
                self.index = index
                self.marks = list(marks)

            def copy(self):
                return MarkedFrame(self.index, self.marks)

            def __setitem__(self, region, inset):
                self.marks.extend(inset.marks)

        class ImmediateWorker:
            def __init__(self, process):
                self.process = process
                self.latest = self.output = None
                self.completed = 0

            def submit(self, item):
                self.output = self.latest
                self.latest = self.process(item)
                self.completed += 1

            def snapshot(self):
                return self.output

            def close(self):
                pass

        camera, pipeline, qr, recorder = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        phone, sender = MagicMock(), MagicMock()
        sender.submit.return_value = True
        phone.phone_confirmed = phone.waiting_for_qr_phone = False
        phone.phone_since = None
        qr.driver_id, qr.driver_name = "TX-001", "Driver"
        qr.session_id, qr.vehicle_plate = "session-1", "51A-12345"
        qr.driver_qr_visible = False
        qr.qr_scanning_visible = False
        frames = [
            (None, 0.0, 3.0, "YAWN", 0.0),
            (None, 0.0, 0.0, "DISTRACTED LEFT", 0.0),
            (True, 1.4, 0.0, "ACTIVE", 0.0),
            (True, 1.5, 0.0, "DROWSY", cfg.EYE_MAX_SAMPLE_GAP_SECONDS + 0.1),
            (True, 1.5, 0.0, "DROWSY", 0.0),
            (True, 1.8, 0.0, "DROWSY", 0.0),
            (None, 0.0, 0.0, "UNKNOWN", 0.0),
            (True, 1.5, 0.0, "DROWSY", 0.0),
            (False, 0.0, 0.0, "ACTIVE", 0.0),
            (True, 1.5, 0.0, "DROWSY", 0.0),
        ]
        frames += [
            (None, 0.0, 0.0, "TURN LEFT", 0.0),
            (None, 0.0, 0.0, "DISTRACTED LEFT", 0.0),
            (None, 0.0, 0.0, "DISTRACTED LEFT", cfg.POSE_LOST_RESET_SECONDS + 0.1),
            (None, 0.0, 0.0, "DISTRACTED LEFT", 0.0),
            (None, 0.0, 0.0, "DISTRACTED LEFT", 0.0),
        ]
        clock = types.SimpleNamespace(now=0.0, monotonic=lambda: clock.now, perf_counter=lambda: 0.0)

        def read():
            index = next(frame_number)
            clock.now = index / 4
            return camera_module.CameraFrame(MarkedFrame(index))

        def process(frame, now, yawn):
            frame.marks.append("eye and pose overlays")
            closed, closed_duration, mouth_duration, state, lag = frames[round(now * 4)]
            clock.now = now + lag
            index = round(now * 4)
            result = FrameResult(face_detected=True, eyes_closed=closed, yawn_confirmed=index == 0,
                                 eye_closed_duration=closed_duration, mouth_duration=mouth_duration)
            if index >= 10:
                pipeline.head.turn_start_time = -2.25
                pipeline.head.turn_direction = "LEFT"
                result.turn_duration = now - pipeline.head.turn_start_time
                result.head_turn_reliable = index != 11
            if closed is not None:
                label = "Closed" if closed else "Open"
                result.left_result = (label, 0.91)
                result.right_result = (label, 0.88)
                result.left_eye_box = (100, 98, 130, 115)
                result.right_eye_box = (148, 97, 178, 113)
            return result, state, 0.0

        def update_phone(frame, predictions, geometry, now, *, driver_qr_visible):
            if now in (1.25, 1.50, 3.50):
                phone.last_phone_seen_at = now
                return True
            return False

        def record(frame, *args, event_type):
            # A full evidence queue may require a retry within one phone episode.
            return event_type != "phone_use" or frame.index != 5

        camera.read.side_effect = read
        pipeline.process.side_effect = process
        phone.update.side_effect = update_phone
        recorder.submit.side_effect = record
        for web_enabled, hardware_enabled in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(web_enabled=web_enabled, hardware_enabled=hardware_enabled):
                qr.session_id = "session-1" if web_enabled else None
                frame_number = iter(range(len(frames)))
                phone.last_phone_seen_at = None
                recorder.reset_mock()
                sender.reset_mock()
                audio_key = "test-audio-key" if hardware_enabled else ""
                head_alerts = []
                environment = {"PBL4_SERVICE_TOKEN": "test-key", "PBL4_AUDIO_KEY": audio_key}
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(cfg, "WEB_STREAM_ENABLED", web_enabled))
                    stack.enter_context(patch.dict(realtime.os.environ, environment))
                    make_sender = stack.enter_context(patch.object(realtime, "Esp32AlertSender", return_value=sender))
                    stack.enter_context(patch.object(realtime, "CameraManager", return_value=camera))
                    stack.enter_context(patch.object(realtime, "FacePipeline", return_value=pipeline))
                    stack.enter_context(patch.object(realtime, "UnifiedInference", return_value=self.engine))
                    stack.enter_context(patch.object(realtime, "load_optional_phone_detector", return_value=phone))
                    stack.enter_context(patch.object(realtime, "QRIdentity", return_value=qr))
                    stack.enter_context(patch.object(realtime, "LatestWorker", ImmediateWorker))
                    stack.enter_context(patch.object(realtime, "time", clock))
                    alarm = stack.enter_context(patch.object(realtime, "play_drowsy_alarm"))
                    stack.enter_context(patch.object(realtime, "play_head_turn_alarm",
                                                     side_effect=lambda: head_alerts.append(clock.now)))
                    hub = stack.enter_context(patch.object(streaming, "StreamHub"))
                    stack.enter_context(patch.object(streaming, "StreamServer"))
                    stack.enter_context(patch.object(driving_events, "DrivingEventRecorder", return_value=recorder))
                    stack.enter_context(patch.object(realtime.cv2, "putText",
                                                     side_effect=lambda frame, text, *args: frame.marks.append(text)))
                    stack.enter_context(patch.object(realtime.cv2, "rectangle",
                                                     side_effect=lambda frame, p1, p2, *args: frame.marks.append((p1, p2))))
                    show = stack.enter_context(patch.object(realtime.cv2, "imshow"))
                    stack.enter_context(patch.object(realtime.cv2, "waitKey",
                                                     side_effect=[0] * (len(frames) - 1) + [ord("q")]))
                    self.assertEqual(realtime.run_realtime(), 0)
                self.assertEqual(alarm.call_count, 0 if hardware_enabled else 2)
                self.assertEqual(head_alerts, [] if hardware_enabled else [3.25])
                if hardware_enabled:
                    make_sender.assert_called_once_with(cfg.ESP32_IP, audio_key)
                    sender.close.assert_called_once()
                    self.assertEqual([call.args for call in sender.submit.call_args_list], [
                        ("yawn", 0.0), ("drowsy", 1.0), ("phone", 1.25), ("drowsy", 2.25),
                        ("inattentive_gaze", 3.25), ("phone", 3.5),
                    ])
                else:
                    make_sender.assert_not_called()
                recorded = (
                    [{"event_type": name} for name in ("drowsy", "phone_use", "phone_use", "drowsy", "distracted", "phone_use")]
                    if web_enabled else []
                )
                self.assertEqual([call.kwargs for call in recorder.submit.call_args_list], recorded)
                for call in recorder.submit.call_args_list:
                    self.assertEqual(call.args[0].marks, [])
                previews = [call.args[1] for call in show.call_args_list]
                self.assertEqual(len(previews), len(frames))
                eye_labels = {True: "Eyes: CLOSED", False: "Eyes: OPEN", None: "Eyes: --"}
                for index, preview in enumerate(previews):
                    closed = frames[index - 1][0] if index else None
                    fps, eyes, *marks, state = preview.marks
                    expected_state = frames[index - 1][3] if index else "UNKNOWN"
                    self.assertEqual(state, f"STATE: {expected_state}")
                    self.assertTrue(fps.startswith("FPS: "))
                    self.assertEqual(eyes, eye_labels[closed])
                    if closed is None:
                        self.assertEqual(preview.index, index)
                        self.assertEqual(marks, [])
                    else:
                        label = "Closed" if closed else "Open"
                        self.assertEqual(preview.index, index - 1)
                        self.assertEqual(marks, [((100, 98), (130, 115)), f"L: {label} 91%",
                                                 ((148, 97), (178, 113)), f"R: {label} 88%"])
                if web_enabled:
                    streamed = hub.return_value.publish.call_args_list
                    self.assertEqual(len(streamed), len(frames) - 1)
                    self.assertEqual(streamed[0].args[0].marks, [((0, 452), (640, 480)), "STATE: YAWN"])
                    self.assertEqual(streamed[2].args[0].marks, [
                        ((100, 98), (130, 115)), ((148, 97), (178, 113)),
                        ((0, 452), (640, 480)), "STATE: ACTIVE",
                    ])

    def test_realtime_dispatches_take_a_break_once_without_windows_alarm(self):
        from pbl4 import driving_events, realtime, streaming

        class StubFrame:
            shape = (480, 640, 3)

            def copy(self):
                return StubFrame()

        class ImmediateWorker:
            def __init__(self, process):
                self.process = process
                self.latest = self.output = None
                self.completed = 0

            def submit(self, item):
                self.output = self.latest
                self.latest = self.process(item)
                self.completed += 1

            def snapshot(self):
                return self.output

            def close(self):
                pass

        times = [1.0, 1.25, 6.5, 405.0, 405.25]
        break_windows = [6.0, 6.0, 6.0, 410.0, 410.0]
        camera, pipeline, qr = MagicMock(), MagicMock(), MagicMock()
        camera.cap.stats.return_value = None
        sender = MagicMock()
        sender.submit.return_value = True
        qr.driver_id = qr.session_id = qr.vehicle_plate = None
        qr.driver_qr_visible = qr.qr_scanning_visible = False
        clock = types.SimpleNamespace(now=0.0, monotonic=lambda: clock.now, perf_counter=lambda: 0.0)

        def read():
            clock.now = times[next(idx_iter)]
            return camera_module.CameraFrame(StubFrame())

        def process(frame, now, yawn):
            pos = times.index(now)
            result = FrameResult(face_detected=True, break_reminder_until=break_windows[pos])
            return result, "TAKE A BREAK" if now < break_windows[pos] else "ACTIVE", 0.0

        camera.read.side_effect = read
        pipeline.process.side_effect = process

        for audio_key in ("", "test-audio-key"):
            with self.subTest(hardware_enabled=bool(audio_key)):
                idx_iter = iter(range(len(times)))
                sender.reset_mock()
                env = {"PBL4_SERVICE_TOKEN": "", "PBL4_AUDIO_KEY": audio_key}
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(cfg, "WEB_STREAM_ENABLED", False))
                    stack.enter_context(patch.dict(realtime.os.environ, env))
                    stack.enter_context(patch.object(realtime, "Esp32AlertSender", return_value=sender))
                    stack.enter_context(patch.object(realtime, "CameraManager", return_value=camera))
                    stack.enter_context(patch.object(realtime, "FacePipeline", return_value=pipeline))
                    stack.enter_context(patch.object(realtime, "UnifiedInference", return_value=self.engine))
                    stack.enter_context(patch.object(realtime, "load_optional_phone_detector", return_value=None))
                    stack.enter_context(patch.object(realtime, "QRIdentity", return_value=qr))
                    stack.enter_context(patch.object(realtime, "LatestWorker", ImmediateWorker))
                    stack.enter_context(patch.object(realtime, "time", clock))
                    drowsy_alarm = stack.enter_context(patch.object(realtime, "play_drowsy_alarm"))
                    head_alarm = stack.enter_context(patch.object(realtime, "play_head_turn_alarm"))
                    stack.enter_context(patch.object(streaming, "StreamHub"))
                    stack.enter_context(patch.object(streaming, "StreamServer"))
                    stack.enter_context(patch.object(driving_events, "DrivingEventRecorder"))
                    stack.enter_context(patch.object(realtime.cv2, "imshow"))
                    stack.enter_context(patch.object(realtime.cv2, "putText"))
                    stack.enter_context(patch.object(realtime.cv2, "waitKey",
                                                     side_effect=[0] * (len(times) - 1) + [ord("q")]))
                    self.assertEqual(realtime.run_realtime(), 0)
                drowsy_alarm.assert_not_called()
                head_alarm.assert_not_called()
                if audio_key:
                    self.assertEqual([c.args for c in sender.submit.call_args_list], [
                        ("take_a_break", 1.0),
                        ("take_a_break", 405.0),
                    ])
                else:
                    sender.submit.assert_not_called()

    def test_unmonitored_anticheat_closes_deadzone_and_resets_only_on_real_recovery(self):
        with patch.object(pipeline_module, "EyeMonitor") as eye_factory:
            pipeline = pipeline_module.FacePipeline(640, self.engine)
        pipeline.face_mesh = MagicMock()
        landmarks = [types.SimpleNamespace(x=0.5, y=0.5)] * 400
        pipeline.head.baseline_yaw = 0.0
        pipeline.head.baseline_pitch = 0.0
        pipeline.head.baseline_roll = 0.0

        def step_deadzone(now):
            pipeline.face_mesh.process.return_value = types.SimpleNamespace(
                multi_face_landmarks=[types.SimpleNamespace(landmark=landmarks)]
            )
            eye_factory.return_value.update.side_effect = None
            with patch.object(head_module, "estimate_head_pose", return_value=(25.0, 0.0, 0.0, [])):
                return pipeline.process(FakeFrame(), now, ("no_yawn", 0.9))

        def step_monitored(now):
            pipeline.face_mesh.process.return_value = types.SimpleNamespace(
                multi_face_landmarks=[types.SimpleNamespace(landmark=landmarks)]
            )
            def fill_eyes(frame, lm, head, res, t, display_frame=None):
                res.left_result = ("Open", 0.95)
                res.right_result = ("Open", 0.94)
            eye_factory.return_value.update.side_effect = fill_eyes
            with patch.object(head_module, "estimate_head_pose", return_value=(0.0, 0.0, 0.0, [])):
                return pipeline.process(FakeFrame(), now, ("no_yawn", 0.9))

        for now in (1.0, 1.5, 2.0, 2.5):
            res, state, _ = step_deadzone(now)
            self.assertFalse(res.unmonitored_distracted)
        # Brief single-frame peek (< STRAIGHT_CONFIRM_SECONDS) must not reset the cheat timer.
        step_monitored(3.0)
        res, _, _ = step_deadzone(3.1)
        self.assertFalse(res.unmonitored_distracted)
        for now in (4.0, 4.5, 5.0, 5.5, 6.0):
            res, state, _ = step_deadzone(now)
        self.assertTrue(res.unmonitored_distracted)
        self.assertEqual(state, "DISTRACTED POSE")
        self.assertEqual(res.distracted_since, 1.0)

        # Genuine sustained frontal monitoring (>= STRAIGHT_CONFIRM_SECONDS) clears distraction.
        step_monitored(6.5)
        res, state, _ = step_monitored(7.0)
        self.assertFalse(res.unmonitored_distracted)
        self.assertEqual(res.unmonitored_duration, 0.0)
        self.assertEqual(state, "ACTIVE")

        # QR scanning pauses/resets unmonitored distraction tracking.
        for now in (8.0, 9.0, 10.0, 11.0, 12.0):
            step_deadzone(now)
        pipeline.auto_calibration_enabled = False
        res, _, _ = step_deadzone(12.5)
        self.assertFalse(res.unmonitored_distracted)

    def test_draw_web_frame_shows_eyes_phone_and_state_without_metrics(self):
        frame = FakeFrame()
        marks = []
        result = FrameResult(
            left_eye_box=(10, 20, 30, 40),
            right_eye_box=(50, 20, 70, 40),
            phone_boxes=[(120, 140, 220, 300)],
            phone_status="PHONE USE",
        )
        with patch("pbl4.display.cv2.rectangle", side_effect=lambda f, p1, p2, *a: marks.append((p1, p2))), \
             patch("pbl4.display.cv2.putText", side_effect=lambda f, txt, *a: marks.append(txt)):
            from pbl4.display import draw_web_frame
            draw_web_frame(frame, result, driver_state="ACTIVE")
        self.assertIn("PHONE", marks)
        self.assertIn("STATE: PHONE USE", marks)
        self.assertTrue(any(isinstance(m, tuple) for m in marks))
        self.assertFalse(any("FPS" in str(m) or "Yaw" in str(m) or "ms" in str(m) for m in marks))

    def test_yawn_head_confirmation_and_low_confidence_reset(self):
        mouth = mouth_module.MouthMonitor()
        mouth.update(("yawn", 0.9), FrameResult(), 1.0)
        self.assertEqual(mouth.recent_yawn_until, 0.0)
        result = FrameResult()
        for now in (1.8, 2.6, 3.4):
            mouth.update(("yawn", 0.9), result, now)
        self.assertAlmostEqual(result.mouth_duration, 2.4)
        self.assertEqual(mouth.recent_yawn_until, 0.0)
        mouth.update(("yawn", 0.9), result, 3.5)
        self.assertAlmostEqual(result.mouth_duration, 2.5)
        self.assertTrue(result.yawn_confirmed)
        self.assertAlmostEqual(mouth.recent_yawn_until, 5.5)
        continued = FrameResult()
        mouth.update(("yawn", 0.9), continued, 3.55)
        self.assertFalse(continued.yawn_confirmed)
        mouth.update(("yawn", 0.3), FrameResult(), 3.6)
        self.assertIsNotNone(mouth.mouth_open_since)
        mouth.update(("yawn", 0.3), FrameResult(), 4.1)
        self.assertIsNone(mouth.mouth_open_since)
        mouth.update(("no_yawn", 0.9), FrameResult(), 4.2)
        self.assertIsNone(mouth.mouth_open_since)
        mouth.reset()
        self.assertEqual(mouth.recent_yawn_until, 0.0)

    def test_yawn_fusion_accepts_open_mouth_and_mar_with_brief_miss_grace(self):
        mouth = mouth_module.MouthMonitor()
        result = FrameResult(face_detected=True)
        mouth.update(("no_yawn", 0.99), result, 1.0, open_mouth_conf=0.65, mar=0.35)
        mouth.update(("no_yawn", 0.99), result, 2.0, open_mouth_conf=0.62, mar=0.35)
        # Brief 0.3s dip (<= YAWN_MISS_GRACE_SECONDS) keeps the streak alive.
        mouth.update(("no_yawn", 0.99), result, 2.3, open_mouth_conf=0.0, mar=0.20)
        self.assertAlmostEqual(result.mouth_duration, 1.0)
        self.assertFalse(result.yawn_confirmed)
        mouth.update(("no_yawn", 0.99), result, 3.0, open_mouth_conf=0.70, mar=0.35)
        self.assertAlmostEqual(result.mouth_duration, 2.0)
        mouth.update(("no_yawn", 0.99), result, 3.5, open_mouth_conf=0.72, mar=0.35)
        self.assertAlmostEqual(result.mouth_duration, 2.5)
        self.assertTrue(result.yawn_confirmed)
        # Closing the mouth for >= YAWN_REARM_SECONDS registers one completed yawn.
        mouth.update(("no_yawn", 0.99), FrameResult(face_detected=True), 3.6, open_mouth_conf=0.0, mar=0.10)
        mouth.update(("no_yawn", 0.99), FrameResult(face_detected=True), 4.1, open_mouth_conf=0.0, mar=0.10)
        self.assertEqual(len(mouth.completed_yawns), 1)

        # Wide MAR (>= YAWN_MAR_THRESHOLD) confirms yawn even without open_mouth box or yawn head.
        mouth.reset()
        for now in (10.0, 10.9, 11.8, 12.5):
            mar_result = FrameResult(face_detected=True)
            mouth.update(("no_yawn", 0.99), mar_result, now, open_mouth_conf=0.0, mar=0.55)
        self.assertTrue(mar_result.yawn_confirmed)
        self.assertAlmostEqual(mar_result.mouth_duration, 2.5)

    def test_calculate_mar_and_open_mouth_extraction_guards(self):
        frame = types.SimpleNamespace(shape=(320, 240, 3))
        landmarks = [types.SimpleNamespace(x=0.5, y=0.5)] * 320
        landmarks[mouth_module.MOUTH_LEFT_INNER] = types.SimpleNamespace(x=0.30, y=0.50)
        landmarks[mouth_module.MOUTH_RIGHT_INNER] = types.SimpleNamespace(x=0.70, y=0.50)
        for top, bottom in (
            (mouth_module.MOUTH_TOP, mouth_module.MOUTH_BOTTOM),
            (mouth_module.MOUTH_TOP_LEFT, mouth_module.MOUTH_BOTTOM_LEFT),
            (mouth_module.MOUTH_TOP_RIGHT, mouth_module.MOUTH_BOTTOM_RIGHT),
        ):
            landmarks[top] = types.SimpleNamespace(x=0.50, y=0.40)
            landmarks[bottom] = types.SimpleNamespace(x=0.50, y=0.60)
        expected = (0.20 * 320) / (0.40 * 240)
        self.assertAlmostEqual(mouth_module.calculate_mar(frame, landmarks), expected)
        self.assertIsNone(mouth_module.calculate_mar(frame, landmarks[:100]))
        self.assertEqual(mouth_module.extract_open_mouth_confidence(None, {5: "open_mouth"}), 0.0)
        self.assertEqual(mouth_module.extract_open_mouth_confidence(MagicMock(), {0: "phone"}), 0.0)

        display = importlib.import_module("pbl4.display")
        hold_result = FrameResult(eyes_closed=False, mouth_duration=1.2)
        with patch.object(display, "draw_label") as label:
            display.draw_preview(FakeFrame(), 20.0, hold_result, state="ACTIVE")
            self.assertEqual(label.call_args_list[-1].args[1], "STATE: ACTIVE | Yawn 1.2s")
        break_result = FrameResult(eyes_closed=False)
        with patch.object(display.cv2, "rectangle"), patch.object(display, "draw_label") as label:
            display.draw_web_frame(FakeFrame(), break_result, driver_state="TAKE A BREAK")
            self.assertEqual(label.call_args.args[1], "STATE: TAKE A BREAK")
            self.assertEqual(label.call_args.args[3], (0, 165, 255))

    def test_three_completed_yawns_show_one_break_reminder_and_reset_by_session(self):
        mouth = mouth_module.MouthMonitor()
        head = head_module.HeadPoseMonitor()

        def sample(label, now, confidence=0.9):
            result = FrameResult(face_detected=True)
            mouth.update((label, confidence), result, now)
            return result

        def reach_threshold(start):
            for step in (0.0, 0.8, 1.6, 2.5):
                result = sample("yawn", start + step)
            return result

        def finish(start):
            sample("no_yawn", start + 2.75)
            return sample("no_yawn", start + 3.25)

        for start in (1.0, 12.0):
            yawn = reach_threshold(start)
            self.assertEqual(state_module.classify_driver(yawn, head, mouth, start + 2.5), "YAWN")
            finish(start)
        self.assertEqual(len(mouth.completed_yawns), 2)
        self.assertEqual(mouth.break_reminder_until, 0.0)

        start = 20.0
        reach_threshold(start)
        mouth.mark_missing()
        sample("yawn", start + 2.7, confidence=0.4)
        sample("no_yawn", start + 2.75)
        self.assertEqual(len(mouth.completed_yawns), 2)
        third = sample("no_yawn", start + 3.25)
        self.assertEqual(len(mouth.completed_yawns), 3)
        self.assertIn("TAKE A BREAK", state_module.classify_driver(third, head, mouth, start + 3.25))
        reminder_until = mouth.break_reminder_until
        self.assertEqual(third.break_reminder_until, reminder_until)
        reach_threshold(35.0)
        finish(35.0)
        self.assertEqual(mouth.break_reminder_until, reminder_until)
        self.assertNotIn("TAKE A BREAK", state_module.classify_driver(third, head, mouth, reminder_until))

        for start in (400.0, 410.0, 420.0):
            reach_threshold(start)
            finish(start)
        self.assertEqual(len(mouth.completed_yawns), 3)
        self.assertGreater(mouth.break_reminder_until, 423.25)
        mouth.reset()
        self.assertFalse(mouth.completed_yawns)
        self.assertEqual(mouth.break_reminder_until, 0.0)

    def test_camera_fallback_uses_verified_frame_and_signals_reset(self):
        camera = camera_module.CameraManager()
        esp32, laptop = MagicMock(), MagicMock()
        first, fresh = FakeFrame(), FakeFrame()
        rotated_first, rotated_fresh = FakeFrame(), FakeFrame()
        fallback, laptop_fresh = FakeFrame(), FakeFrame()
        esp32.read.side_effect = [(True, fresh), (False, None), (False, None), (False, None)]
        laptop.read.return_value = (True, laptop_fresh)
        rotation = camera_module.cv2.ROTATE_90_COUNTERCLOCKWISE
        with patch.object(cfg, "CAMERA_MODE", "AUTO"), \
             patch.object(camera_module, "open_esp32_camera", return_value=(esp32, first)), \
             patch.object(camera_module, "open_laptop_camera", return_value=(laptop, fallback)), \
             patch.object(camera_module.time, "sleep"), \
             patch.object(camera_module.cv2, "rotate", side_effect=(rotated_first, rotated_fresh)) as rotate:
            self.assertTrue(camera.open())
            self.assertIs(camera.read().frame, rotated_first)
            esp32.read.assert_not_called()
            self.assertIs(camera.read().frame, rotated_fresh)
            self.assertTrue(camera.read().retry)
            self.assertTrue(camera.read().retry)
            packet = camera.read()
            self.assertTrue(packet.switched)
            self.assertIs(packet.frame, fallback)
            self.assertIs(camera.read().frame, laptop_fresh)
            self.assertEqual(camera.active_camera, "LAPTOP")
            self.assertEqual([call.args for call in rotate.call_args_list],
                             [(first, rotation), (fresh, rotation)])
            esp32.release.assert_called_once()
            camera.close()
            laptop.release.assert_called_once()

    def test_esp32_only_mode_does_not_fallback(self):
        camera = camera_module.CameraManager()
        camera.cap = MagicMock()
        camera.cap.read.return_value = (False, None)
        camera.active_camera = "ESP32"
        with patch.object(cfg, "CAMERA_MODE", "ESP32"), patch.object(camera_module, "open_laptop_camera") as laptop:
            packet = camera.read()
            self.assertIsNone(packet.frame)
            self.assertFalse(packet.retry)
            laptop.assert_not_called()

    def test_pipeline_face_and_no_face_paths(self):
        with patch.object(pipeline_module, "EyeMonitor") as eye_factory:
            pipeline = pipeline_module.FacePipeline(640, self.engine)
        pipeline.face_mesh = MagicMock()
        pipeline.face_mesh.process.return_value = types.SimpleNamespace(multi_face_landmarks=None)
        pipeline.mouth.mouth_open_since = 1.0
        result, state, _ = pipeline.process(FakeFrame(), 2.0, ("no_yawn", 0.9))
        self.assertEqual(state, "UNKNOWN")
        self.assertIsNone(pipeline.mouth.mouth_open_since)
        eye_factory.return_value.mark_missing.assert_called()
        landmarks = [types.SimpleNamespace(x=0.5, y=0.5)] * 400
        pipeline.face_mesh.process.return_value = types.SimpleNamespace(
            multi_face_landmarks=[types.SimpleNamespace(landmark=landmarks)])
        with patch.object(head_module, "estimate_head_pose", return_value=(0, 0, 0, [])):
            result, _, _ = pipeline.process(FakeFrame(), 3.0, ("no_yawn", 0.9))
        self.assertTrue(result.face_detected)
        self.assertTrue(result.eye_tracking_allowed)
        pipeline.reset()
        self.assertIsNone(pipeline.head.baseline_yaw)
        pipeline.close()
        pipeline.face_mesh.close.assert_called_once()

    def test_pipeline_can_report_profile_turn_without_face_mesh_or_eye_crops(self):
        with patch.object(pipeline_module, "EyeMonitor") as eye_factory:
            pipeline = pipeline_module.FacePipeline(640, self.engine)
        pipeline.face_mesh.process.return_value = types.SimpleNamespace(multi_face_landmarks=None)
        pipeline.head.baseline_yaw = 0.0
        with patch.object(pipeline.profile, "observe", return_value=("LEFT", True)):
            pipeline.process(FakeFrame(), 1.0, ("no_yawn", 0.9))
            result, state, _ = pipeline.process(FakeFrame(), 1.4, ("no_yawn", 0.9))
        self.assertEqual(state, "TURN LEFT")
        self.assertFalse(result.face_detected)
        self.assertTrue(result.head_turn_reliable)
        self.assertIsNone(result.eyes_closed)
        eye_factory.return_value.update.assert_not_called()
        eye_factory.return_value.mark_missing.assert_called()

    def test_application_continues_after_phone_failure_and_cleans_up(self):
        camera, pipeline, phone = MagicMock(), MagicMock(), MagicMock()
        camera.active_camera = "LAPTOP"
        camera.read.return_value = camera_module.CameraFrame(FakeFrame(), switched=True)
        pipeline.process.return_value = (FrameResult(), "UNKNOWN", 0.0)
        phone.update.side_effect = RuntimeError("optional model failed")
        with patch.object(app_module, "CameraManager", return_value=camera), \
             patch.object(app_module, "FacePipeline", return_value=pipeline), \
             patch.object(app_module, "load_optional_phone_detector", return_value=phone), \
             patch.object(app_module.cv2, "waitKey", return_value=ord("q")):
            self.assertEqual(app_module.run_synchronous(), 0)
        self.model_factory.assert_called_once_with(cfg.MODEL_PATH)
        self.engine.predict_scene.assert_called_once()
        pipeline.reset.assert_called_once()
        pipeline.process.assert_called_once()
        phone.draw.assert_not_called()
        camera.close.assert_called_once()
        pipeline.close.assert_called_once()

    def test_application_cleanup_on_startup_and_processing_failures(self):
        for startup_failure in (True, False):
            with self.subTest(startup_failure=startup_failure):
                camera, pipeline = MagicMock(), MagicMock()
                camera.open.return_value = not startup_failure
                camera.read.return_value = camera_module.CameraFrame(FakeFrame())
                pipeline.process.side_effect = RuntimeError("processing failure")
                with patch.object(app_module, "CameraManager", return_value=camera), \
                     patch.object(app_module, "FacePipeline", return_value=pipeline), \
                     patch.object(app_module, "load_optional_phone_detector", return_value=None):
                    if startup_failure:
                        self.assertEqual(app_module.run_synchronous(), 1)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "processing failure"):
                            app_module.run_synchronous()
                camera.close.assert_called_once()
                pipeline.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
