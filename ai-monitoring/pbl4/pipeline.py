"""Coordinate face analysis without owning a camera or an OpenCV window."""
import time

import cv2
import mediapipe as mp

from . import config as cfg
from .driver_state import classify_driver
from .eyes import EyeMonitor
from .head_pose import HeadPoseMonitor
from .mouth import MouthMonitor, calculate_mar, extract_open_mouth_confidence
from .profile_turn import FaceProfileTracker
from .results import FrameResult


class FacePipeline:
    def __init__(self, process_width, inference):
        self.process_width = process_width
        self.eyes = EyeMonitor(inference)
        self.head = HeadPoseMonitor()
        self.profile = FaceProfileTracker()
        self.mouth = MouthMonitor()
        self._pending_predictions = None
        self.auto_calibration_enabled = True
        self.unmonitored_since = None
        self.last_unmonitored_sample_at = None
        self.monitored_recovery_since = None
        self.face_mesh = mp.solutions.face_mesh.FaceMesh(
            static_image_mode=False,
            max_num_faces=1,
            refine_landmarks=cfg.REFINE_LANDMARKS,
            min_detection_confidence=0.5,
            min_tracking_confidence=0.5,
        )

    def _reset_distraction_tracker(self):
        self.unmonitored_since = None
        self.last_unmonitored_sample_at = None
        self.monitored_recovery_since = None

    def reset(self):
        """A different camera requires a new pose baseline and fresh timers."""
        self.head.reset()
        self.profile.reset()
        self.eyes.reset()
        self.mouth.reset()
        self._pending_predictions = None
        self._reset_distraction_tracker()

    def set_scene_predictions(self, predictions):
        """Attach raw detector output from predict_scene for the next process() call."""
        self._pending_predictions = predictions

    def calibrate(self):
        if self.head.calibrate():
            self.profile.calibrate()
            self._reset_distraction_tracker()
            return True
        return False

    def recalibrate(self):
        """Apply immediate calibration when steady, or re-arm automatic calibration."""
        if self.calibrate():
            return True
        self.head.reset_calibration()
        self.profile.reference_offset = None
        self.profile.direction = None
        self._reset_distraction_tracker()
        print('[CALIBRATION] Re-armed: look straight ahead to auto-calibrate.')
        return False

    def process(self, frame, now, yawn_prediction, *, predictions=None):
        if predictions is None:
            predictions = self._pending_predictions
        self._pending_predictions = None
        raw_frame = frame.copy()
        height, width = frame.shape[:2]
        if width > self.process_width:
            process_height = max(1, int(height * self.process_width / width))
            process_frame = cv2.resize(
                frame, (self.process_width, process_height), interpolation=cv2.INTER_AREA
            )
        else:
            process_frame = frame

        rgb = cv2.cvtColor(process_frame, cv2.COLOR_BGR2RGB)
        started = time.perf_counter()
        mesh_result = self.face_mesh.process(rgb)
        mesh_ms = (time.perf_counter() - started) * 1000.0
        result = FrameResult(face_detected=bool(mesh_result.multi_face_landmarks))

        landmarks = mesh_result.multi_face_landmarks[0].landmark if result.face_detected else None
        self.head.update(
            frame,
            landmarks,
            result,
            now,
            profile=self.profile,
            rgb=rgb,
            allow_auto_calibrate=self.auto_calibration_enabled,
        )
        if (self.auto_calibration_enabled and self.head.baseline_yaw is not None
                and self.profile.reference_offset is None and result.pose_valid
                and result.relative_yaw is not None
                and abs(result.relative_yaw) <= cfg.EYE_MAX_RELATIVE_YAW):
            self.profile.calibrate()
        inference = getattr(self.eyes, "inference", None)
        class_names = getattr(inference, "names", None)
        open_mouth_conf = extract_open_mouth_confidence(predictions, class_names)
        if result.face_detected:
            # Pose gates eyes; both classifiers, open_mouth box, and MAR support face checks.
            self.eyes.update(raw_frame, landmarks, self.head, result, now, display_frame=frame)
            mar = calculate_mar(raw_frame, landmarks)
            self.mouth.update(
                yawn_prediction,
                result,
                now,
                open_mouth_conf=open_mouth_conf,
                mar=mar,
            )
        elif open_mouth_conf >= cfg.YAWN_OPEN_MOUTH_CONFIDENCE:
            self.eyes.mark_missing()
            result.eyes_status = "UNAVAILABLE"
            self.mouth.update(
                yawn_prediction,
                result,
                now,
                open_mouth_conf=open_mouth_conf,
                mar=None,
            )
        else:
            self.eyes.mark_missing()
            self.mouth.mark_missing()
            result.eyes_status = "UNAVAILABLE"

        self.head.expire_missing(result, now)
        self._update_distraction_tracker(result, now)
        state = classify_driver(result, self.head, self.mouth, now)
        return result, state, mesh_ms

    def _update_distraction_tracker(self, result, now):
        # Close the 22-28 deg yaw gap, head-tilt gap, and face-occlusion cheat vector.
        if not self.auto_calibration_enabled:
            self._reset_distraction_tracker()
            result.unmonitored_duration = 0.0
            result.unmonitored_distracted = False
            result.distracted_since = None
            return

        if (self.last_unmonitored_sample_at is not None
                and now - self.last_unmonitored_sample_at >= cfg.POSE_LOST_RESET_SECONDS):
            self._reset_distraction_tracker()
        self.last_unmonitored_sample_at = now

        eyes_monitored = result.left_result is not None and result.right_result is not None
        if eyes_monitored:
            if self.unmonitored_since is not None:
                if self.monitored_recovery_since is None:
                    self.monitored_recovery_since = now
                if now - self.monitored_recovery_since >= cfg.STRAIGHT_CONFIRM_SECONDS:
                    self.unmonitored_since = None
                    self.monitored_recovery_since = None
        else:
            self.monitored_recovery_since = None
            if self.unmonitored_since is None:
                self.unmonitored_since = now

        if self.unmonitored_since is not None:
            result.unmonitored_duration = max(0.0, now - self.unmonitored_since)
            result.unmonitored_distracted = result.unmonitored_duration >= cfg.DISTRACTED_SECONDS
            result.distracted_since = self.unmonitored_since if result.unmonitored_distracted else None
        else:
            result.unmonitored_duration = 0.0
            result.unmonitored_distracted = False
            result.distracted_since = None

    def close(self):
        self.face_mesh.close()
        self.profile.close()
