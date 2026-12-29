"""Live preview with a single latest-frame inference worker (no frame backlog)."""
import threading
import time
import os
from collections import deque
from datetime import datetime, timezone

import cv2

from . import config as cfg
from .alarm import play_drowsy_alarm, play_head_turn_alarm
from .application import load_optional_phone_detector
from .camera import CameraManager
from .display import draw_preview, draw_web_frame
from .esp32_alerts import Esp32AlertSender
from .inference import UnifiedInference
from .pipeline import FacePipeline
from .qr import QRIdentity


class LatestWorker:
    def __init__(self, process):
        self.process = process
        self.condition = threading.Condition()
        self.pending = None
        self.output = None
        self.error = None
        self.completed = 0
        self.stopping = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def submit(self, item):
        with self.condition:
            self.pending = item
            self.condition.notify()

    def _run(self):
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.stopping or self.pending is not None)
                    if self.stopping:
                        return
                    item, self.pending = self.pending, None
                output = self.process(item)
                with self.condition:
                    self.output = output
                    self.completed += 1
        except BaseException as exc:
            with self.condition:
                self.error = exc

    def snapshot(self):
        with self.condition:
            if self.error is not None:
                raise RuntimeError("Inference worker failed") from self.error
            return self.output

    def close(self):
        with self.condition:
            self.stopping = True
            self.condition.notify()
        self.thread.join()


def run_realtime():
    camera = CameraManager()
    pipeline = worker = None
    hub = server = recorder = alerts = None
    calibrate = threading.Event()
    reset_identity = threading.Event()
    session_lock = threading.Lock()
    try:
        if cfg.WEB_STREAM_ENABLED:
            if os.environ.get('PBL4_SERVICE_TOKEN'):
                from .driving_events import DrivingEventRecorder
                try:
                    recorder = DrivingEventRecorder()
                except OSError as exc:
                    print(f'[EVENT] Evidence storage unavailable: {exc}')
            from .streaming import StreamHub, StreamServer
            hub = StreamHub(jpeg_quality=cfg.WEB_STREAM_JPEG_QUALITY, max_fps=cfg.WEB_STREAM_MAX_FPS)
            server = StreamServer(hub, host=cfg.WEB_STREAM_HOST, port=cfg.WEB_STREAM_PORT,
                                  api_key=os.environ.get('PBL4_STREAM_TOKEN'),
                                  end_session=lambda session_id: end_session(session_id),
                                  trigger_calibrate=lambda session_id=None: request_calibration(session_id))
            server.start()
            print(f"AI web bridge: http://{cfg.WEB_STREAM_HOST}:{cfg.WEB_STREAM_PORT} (waiting for QR)")
        engine = UnifiedInference(cfg.MODEL_PATH)
        pipeline = FacePipeline(cfg.PROCESS_WIDTH, engine)
        phone = load_optional_phone_detector(engine)
        if not camera.open():
            return 1
        audio_key = os.environ.get("PBL4_AUDIO_KEY")
        if audio_key:
            alerts = Esp32AlertSender(cfg.ESP32_IP, audio_key)
            print(f"[ESP32 ALERT] Sender ready on {cfg.ESP32_IP}:80", flush=True)
        window_name = "Driver Monitoring System"
        cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(window_name, 800, 600)
        generation = 0
        worker_generation = 0
        qr = QRIdentity()
        next_scan = 0.0
        tracked_session = None
        phone_event_saved = False
        phone_alert_sent = False
        drowsy_event_saved = False
        drowsy_alarm_played = False
        distracted_alert_sent = False
        distracted_event_saved = False
        last_alerted_turn = None
        last_alerted_break_until = 0.0
        last_phone_debug = None
        last_phone_debug_at = 0.0

        def end_session(session_id):
            """HTTP stop request: immediately block old frames, then clear worker identity."""
            with session_lock:
                if hub is None or hub.status()["session_id"] != session_id:
                    return False
                reset_identity.set()
                if alerts is not None:
                    alerts.discard_pending()
                hub.clear()
                return True

        def request_calibration(session_id=None):
            """HTTP recalibration request from the admin UI."""
            with session_lock:
                if session_id is not None and (hub is None or hub.status()["session_id"] != session_id):
                    return False
                calibrate.set()
                return True

        def process(item):
            nonlocal phone, worker_generation, next_scan, tracked_session
            nonlocal phone_event_saved, phone_alert_sent, drowsy_event_saved, drowsy_alarm_played
            nonlocal distracted_alert_sent, distracted_event_saved, last_alerted_turn
            nonlocal last_alerted_break_until, last_phone_debug, last_phone_debug_at
            raw_frame, captured_at, source_generation, captured_utc = item
            # The same raw frame is used for evidence and aligned local overlays.
            frame = raw_frame.copy()
            if source_generation != worker_generation:
                pipeline.reset()
                drowsy_alarm_played = False
                distracted_alert_sent = False
                distracted_event_saved = False
                last_alerted_turn = None
                last_alerted_break_until = 0.0
                qr.clear()
                worker_generation = source_generation
                next_scan = 0.0
            if reset_identity.is_set():
                qr.clear()
                pipeline.mouth.reset()
                drowsy_alarm_played = False
                distracted_alert_sent = False
                distracted_event_saved = False
                last_alerted_turn = None
                last_alerted_break_until = 0.0
                reset_identity.clear()
                next_scan = time.monotonic() + cfg.QR_SCAN_INTERVAL_SECONDS
            if time.monotonic() >= next_scan:
                qr.scan(frame)
                next_scan = time.monotonic() + cfg.QR_SCAN_INTERVAL_SECONDS
            identity = (qr.driver_id, qr.driver_name, qr.session_id)
            if qr.session_id != tracked_session:
                tracked_session = qr.session_id
                phone_event_saved = False
                phone_alert_sent = False
                drowsy_event_saved = False
                drowsy_alarm_played = False
                distracted_alert_sent = False
                distracted_event_saved = False
                last_alerted_turn = None
                last_alerted_break_until = 0.0
                if alerts is not None:
                    alerts.discard_pending()
                if phone is not None:
                    phone.clear_history(wait_for_qr_phone=qr.session_id is not None)
                pipeline.reset()
            with session_lock:
                if hub is not None and source_generation == generation:
                    if identity[0] and identity[2] and not reset_identity.is_set():
                        hub.set_identity(*identity)
                    else:
                        hub.clear()
            if calibrate.is_set():
                pipeline.recalibrate()
                distracted_alert_sent = False
                distracted_event_saved = False
                last_alerted_turn = None
                calibrate.clear()

            predictions, yawn, geometry = engine.predict_scene(frame)
            phone_confirmed = False
            if phone is not None:
                try:
                    if (phone.last_phone_seen_at is not None and
                            captured_at - phone.last_phone_seen_at >= cfg.PHONE_REARM_SECONDS):
                        phone_event_saved = False
                        phone_alert_sent = False
                    phone_confirmed = phone.update(
                        frame, predictions, geometry, captured_at, driver_qr_visible=qr.driver_qr_visible
                    )
                    if phone.waiting_for_qr_phone:
                        phone_event_saved = False
                        phone_alert_sent = False
                except Exception as exc:
                    print(f"Phone detector disabled: {exc}")
                    phone = None
            qr_cal_blocked = bool(
                qr.driver_qr_visible
                or qr.qr_scanning_visible
                or (phone is not None and phone.waiting_for_qr_phone)
            )
            pipeline.auto_calibration_enabled = not qr_cal_blocked
            pipeline.set_scene_predictions(predictions)
            result, state, _ = pipeline.process(frame, captured_at, yawn)
            result.phone_qr_pending = phone is not None and phone.waiting_for_qr_phone
            if phone is not None:
                cached = getattr(phone, "cached_boxes", None)
                if isinstance(cached, (list, tuple)):
                    result.phone_boxes = [
                        (x1, y1, x2, y2)
                        for x1, y1, x2, y2, _, cls_name in cached
                        if cls_name == "phone"
                    ]
                if phone.phone_confirmed:
                    result.phone_status = "PHONE USE"
                elif result.phone_qr_pending:
                    result.phone_status = "QR WAIT"
                elif phone.phone_since is not None:
                    result.phone_status = "PHONE HOLD"
            result_age = time.monotonic() - captured_at
            fresh_eyes = result_age <= cfg.EYE_MAX_SAMPLE_GAP_SECONDS
            drowsy_confirmed = (fresh_eyes and result.eyes_closed is True
                                and result.eye_closed_duration >= cfg.CLOSED_EYES_SECONDS)
            if fresh_eyes and result.eyes_closed is False:
                drowsy_event_saved = False
                drowsy_alarm_played = False
            turn_start = pipeline.head.turn_start_time
            head_turn_fresh = (
                result.head_turn_reliable and result.turn_duration >= cfg.DISTRACTED_SECONDS
                and result_age < cfg.POSE_LOST_RESET_SECONDS and turn_start is not None
            )
            unmonitored_fresh = (
                not qr_cal_blocked
                and bool(getattr(result, "unmonitored_distracted", False))
                and result_age < cfg.POSE_LOST_RESET_SECONDS
                and getattr(result, "distracted_since", None) is not None
            )
            distracted_due = not qr_cal_blocked and (head_turn_fresh or unmonitored_fresh)
            if (not distracted_due and result_age < cfg.POSE_LOST_RESET_SECONDS
                    and not getattr(result, "unmonitored_distracted", False) and turn_start is None
                    and (result.left_result is not None or result.right_result is not None or result.pose_valid)):
                distracted_alert_sent = False
                distracted_event_saved = False
                last_alerted_turn = None
            elif (head_turn_fresh and not getattr(result, "unmonitored_distracted", False)
                  and last_alerted_turn is not None and turn_start != last_alerted_turn):
                distracted_alert_sent = False
                distracted_event_saved = False
            with session_lock:
                if source_generation == generation and not reset_identity.is_set():
                    if alerts is not None and result.yawn_confirmed and result_age <= cfg.YAWN_MAX_SAMPLE_GAP_SECONDS:
                        alerts.submit("yawn", captured_at)
                    break_until = getattr(result, "break_reminder_until", 0.0)
                    if (alerts is not None and isinstance(break_until, (int, float))
                            and captured_at < break_until and break_until != last_alerted_break_until
                            and result_age <= cfg.YAWN_MAX_SAMPLE_GAP_SECONDS):
                        if alerts.submit("take_a_break", captured_at):
                            last_alerted_break_until = break_until
                            print("[ALERT] Take a break: 3 yawns in 5 minutes.", flush=True)
                    if distracted_due and not distracted_alert_sent:
                        if alerts is None:
                            play_head_turn_alarm()
                            distracted_alert_sent = True
                            last_alerted_turn = turn_start
                        elif alerts.submit("inattentive_gaze", captured_at):
                            distracted_alert_sent = True
                            last_alerted_turn = turn_start
                        if distracted_alert_sent:
                            reason = pipeline.head.turn_direction if head_turn_fresh else (result.eyes_status or "UNMONITORED")
                            print(f"[ALERT] Prolonged distraction: {reason}.", flush=True)
                    if (alerts is not None and phone_confirmed and not phone_alert_sent
                            and result_age <= cfg.PHONE_MAX_SAMPLE_GAP_SECONDS):
                        phone_alert_sent = alerts.submit("phone", captured_at)
                    if drowsy_confirmed and not drowsy_alarm_played:
                        if alerts is None:
                            play_drowsy_alarm()
                            drowsy_alarm_played = True
                        else:
                            drowsy_alarm_played = alerts.submit("drowsy", captured_at)
                            if not drowsy_alarm_played:
                                play_drowsy_alarm()
                                drowsy_alarm_played = True
                        if drowsy_alarm_played:
                            print("[ALERT] Drowsiness: prolonged eye closure.", flush=True)

            if recorder is not None and qr.session_id and qr.vehicle_plate:
                evidence = (raw_frame, captured_utc, qr.driver_id, qr.vehicle_plate, qr.session_id, qr.evidence_session)
                with session_lock:
                    if source_generation == generation and not reset_identity.is_set():
                        if phone_confirmed and not phone_event_saved:
                            phone_event_saved = recorder.submit(*evidence, event_type='phone_use')
                        if drowsy_confirmed and not drowsy_event_saved:
                            drowsy_event_saved = recorder.submit(*evidence, event_type='drowsy')
                        if distracted_due and not distracted_event_saved:
                            distracted_event_saved = recorder.submit(*evidence, event_type='distracted')
            if cfg.PHONE_DEBUG:
                if phone is None:
                    phase, detected, details = "DISABLED", False, ""
                else:
                    phase, detected, details = phone.debug_status(captured_at)
                delivery = ""
                if phase == "CONFIRMED":
                    if recorder is None:
                        delivery = " evidence=recording_off"
                    elif not qr.session_id or not qr.vehicle_plate:
                        delivery = " evidence=no_qr_session"
                    else:
                        delivery = " evidence=queued" if phone_event_saved else " evidence=not_queued"
                key = (phase, detected, delivery)
                if key != last_phone_debug or captured_at - last_phone_debug_at >= 2.0:
                    print(f"[PHONE] {phase} {details}{delivery}".rstrip(), flush=True)
                    last_phone_debug, last_phone_debug_at = key, captured_at
            return source_generation, captured_at, result, state, identity, raw_frame

        worker = LatestWorker(process)
        frame_times = deque(maxlen=60)
        preview_count = 0
        last_log = time.monotonic()
        last_counts = (0, 0, 0, 0)
        last_frame = None
        last_preview_source = last_preview_result = None
        waiting_shown = False
        print("Live preview + latest-frame AI. Auto-calibrates when looking straight; C: recalibrate; R: clear QR session; Q: quit.")
        while True:
            capture = camera.read()
            now = time.monotonic()
            if now - last_log >= 5.0:
                camera_stats = camera.cap.stats() if hasattr(camera.cap, 'stats') else None
                output = worker.snapshot()
                web_stats = hub.status() if hub is not None else None
                counts = (camera_stats['frames'] if camera_stats else preview_count,
                          worker.completed, preview_count, web_stats['encoded_frames'] if web_stats else 0)
                rates = [max(0, current - previous) / (now - last_log)
                         for current, previous in zip(counts, last_counts)]
                camera_age = camera_stats['frame_age'] if camera_stats else None
                ai_age = None if output is None else round(max(0, now - output[1]), 3)
                web_age = None if web_stats is None else web_stats['frame_age_seconds']
                print(f"[VIDEO] FPS camera={rates[0]:.1f} AI={rates[1]:.1f} preview={rates[2]:.1f} "
                      f"web_encode={rates[3]:.1f} | age(s) camera={camera_age if camera_age is None else round(camera_age, 3)} "
                      f"AI={ai_age} web={web_age if web_age is None else round(web_age, 3)} "
                      f"| reconnects={max(0, camera_stats['connections']-1) if camera_stats else 0} "
                      f"timeouts={camera_stats['timeouts'] if camera_stats else 0}", flush=True)
                last_counts, last_log = counts, now

            if capture.retry:
                if last_frame is not None and not waiting_shown and now - frame_times[-1] >= 2.0:
                    waiting = last_frame.copy()
                    draw_preview(waiting, 0.0)
                    cv2.imshow(window_name, waiting)
                    last_preview_source = None
                    waiting_shown = True
            elif capture.frame is None:
                return 1
            else:
                waiting_shown = False
                if capture.switched:
                    with session_lock:
                        generation += 1
                        if alerts is not None:
                            alerts.discard_pending()
                        if hub is not None:
                            hub.clear()
                    frame_times.clear()
                    calibrate.clear()
                frame_times.append(now)
                camera_fps = ((len(frame_times) - 1) / (now - frame_times[0])
                              if len(frame_times) > 1 and now > frame_times[0] else 0)
                frame = capture.frame
                worker.submit((frame, now, generation, datetime.now(timezone.utc)))
                output = worker.snapshot()
                preview_source, preview_result, preview_state = frame, None, "UNKNOWN"
                if output is not None and output[0] == generation:
                    _, timestamp, result, state, identity, raw_analyzed = output
                    age = now - timestamp
                    has_eyes = result.left_eye_box is not None or result.right_eye_box is not None
                    if age <= cfg.EYE_MAX_SAMPLE_GAP_SECONDS:
                        preview_result = result
                        preview_state = state
                        if has_eyes:
                            preview_source = raw_analyzed
                    driver_id, _, session_id = identity
                    if hub is not None and age < 2.0 and driver_id and session_id:
                        has_phone = bool(result.phone_boxes and not result.phone_qr_pending)
                        web_frame = (raw_analyzed if (has_eyes or has_phone) else frame).copy()
                        draw_web_frame(web_frame, result, driver_state=state)
                        hub.publish(web_frame, driver_id, session_id)

                if preview_source is not last_preview_source or preview_result is not last_preview_result:
                    preview_frame = preview_source.copy()
                    draw_preview(preview_frame, camera_fps, preview_result, state=preview_state)
                    cv2.imshow(window_name, preview_frame)
                    last_preview_source, last_preview_result = preview_source, preview_result
                    preview_count += 1
                last_frame = frame
            key = cv2.waitKey(1) & 0xff
            if key in (ord('q'), ord('Q')):
                return 0
            if key in (ord('c'), ord('C')):
                calibrate.set()
            if key in (ord('r'), ord('R')):
                with session_lock:
                    reset_identity.set()
                    if alerts is not None:
                        alerts.discard_pending()
                    if hub is not None:
                        hub.clear()
    finally:
        camera.close()
        if worker is not None:
            worker.close()
        if alerts is not None:
            alerts.close()
        if recorder is not None:
            recorder.close()
        if server is not None:
            server.close()
        if hub is not None:
            hub.close()
        if pipeline is not None:
            pipeline.close()
        cv2.destroyAllWindows()
