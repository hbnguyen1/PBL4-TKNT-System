"""Estimate turn direction from the Face Detection model when FaceMesh loses a profile."""
from collections import deque
from math import isfinite
from statistics import median, pstdev

import mediapipe as mp

from . import config as cfg


FACE_BOUNDS_LANDMARKS = (10, 33, 152, 234, 263, 454)
MIN_CONFIDENCE = 0.60
MIN_FACE_OVERLAP = 0.25
TURN_START_OFFSET = 0.13
TURN_END_OFFSET = 0.085
CALIBRATION_INTERVAL_SECONDS = 0.20
CALIBRATION_WINDOW_SECONDS = 2.0


def _overlap(a, b):
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0.0, right - left) * max(0.0, bottom - top)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - intersection
    return intersection / union if union > 0 else 0.0


class FaceProfileTracker:
    def __init__(self):
        self.detector = None
        self.reset()

    def reset(self):
        self.face_box = None
        self.face_at = None
        self.direction = None
        self.reference_offset = None
        self.samples = deque(maxlen=12)
        self.next_sample_at = 0.0
        self.last_frame_at = 0.0

    def _follow_mesh(self, landmarks, now):
        if len(landmarks) <= max(FACE_BOUNDS_LANDMARKS):
            return
        points = [landmarks[index] for index in FACE_BOUNDS_LANDMARKS]
        x1, x2 = min(p.x for p in points), max(p.x for p in points)
        y1, y2 = min(p.y for p in points), max(p.y for p in points)
        if all(map(isfinite, (x1, y1, x2, y2))) and x2 > x1 and y2 > y1:
            self.face_box, self.face_at = (x1, y1, x2, y2), now

    def _find_driver(self, rgb):
        if self.detector is None:
            self.detector = mp.solutions.face_detection.FaceDetection(
                model_selection=0, min_detection_confidence=MIN_CONFIDENCE,
            )
        matching = []
        for detection in self.detector.process(rgb).detections or ():
            data = detection.location_data
            bounds = data.relative_bounding_box
            box = (bounds.xmin, bounds.ymin, bounds.xmin + bounds.width, bounds.ymin + bounds.height)
            if (not detection.score or detection.score[0] < MIN_CONFIDENCE or bounds.width <= 0
                    or bounds.height <= 0 or not all(map(isfinite, box))
                    or _overlap(self.face_box, box) < MIN_FACE_OVERLAP or len(data.relative_keypoints) < 3):
                continue
            # Face Detection returns right eye, left eye, then nose tip.
            right_eye, left_eye, nose = data.relative_keypoints[:3]
            offset = (nose.x - (right_eye.x + left_eye.x) / 2) / bounds.width
            if isfinite(offset):
                matching.append((box, offset))
        return matching[0] if len(matching) == 1 else None

    def calibrate(self):
        samples = [offset for at, offset in self.samples if self.last_frame_at - at <= CALIBRATION_WINDOW_SECONDS]
        self.reference_offset = (
            median(samples) if len(samples) >= 3 and pstdev(samples) <= 0.04 else None
        )
        self.direction = None

    def observe(self, rgb, landmarks, pose, now):
        """Return a fresh direction and whether the current pose should be set aside."""
        self.last_frame_at = now
        if pose is not None and self.direction is None:
            self._follow_mesh(landmarks, now)
            if (self.face_at == now and now >= self.next_sample_at
                    and abs(pose[0]) <= cfg.CALIBRATION_MAX_RAW_YAW):
                self.next_sample_at = now + CALIBRATION_INTERVAL_SECONDS
                match = self._find_driver(rgb)
                if match is not None:
                    _, offset = match
                    self.samples.append((now, offset))
            return None, False
        if self.reference_offset is None or self.face_at is None or now - self.face_at >= cfg.POSE_LOST_RESET_SECONDS:
            self.direction = None
            return None, False

        observation = self._find_driver(rgb)
        if observation is not None:
            self.face_box, self.face_at = observation[0], now
            delta = (observation[1] - self.reference_offset) * cfg.YAW_SIGN
            if abs(delta) <= TURN_END_OFFSET:
                self.direction = None
                return ('STRAIGHT', True) if pose is None else (None, False)
            direction = 'RIGHT' if delta > 0 else 'LEFT'
            if abs(delta) >= TURN_START_OFFSET or direction == self.direction:
                self.direction = direction
                return direction, True
        # Keep the transition state during short dropouts, without reusing an old direction as a fresh sample.
        return None, self.direction is not None

    def close(self):
        if self.detector is not None:
            self.detector.close()
