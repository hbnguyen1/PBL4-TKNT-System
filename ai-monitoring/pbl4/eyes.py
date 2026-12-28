"""Shared-model eye classification, ROI extraction and closed-eye timer."""
from collections import deque
from math import dist, isfinite
from statistics import median
import time
from . import config as cfg
from .display import draw_eye_boxes

LEFT_EYE = [33, 133, 159, 145, 160, 144]
RIGHT_EYE = [362, 263, 386, 374, 387, 373]


def _eye_points(frame, landmarks, eye_indices):
    if len(landmarks) <= max(eye_indices):
        return None
    h, w = frame.shape[:2]
    points = [(landmarks[i].x * w, landmarks[i].y * h) for i in eye_indices]
    if not all(isfinite(x) and isfinite(y) for x, y in points):
        return None
    return points


def eye_aspect_ratio(frame, landmarks, eye_indices):
    """Measure the mean upper-to-lower lid gap relative to the corner span."""
    points = _eye_points(frame, landmarks, eye_indices)
    h, w = frame.shape[:2]
    if points is None or not all(0 <= x < w and 0 <= y < h for x, y in points):
        return None
    corner_span = dist(points[0], points[1])
    if corner_span < 8:
        return None
    return (dist(points[2], points[3]) + dist(points[4], points[5])) / (2 * corner_span)


def get_eye_roi(frame, landmarks, eye_indices):
    points = _eye_points(frame, landmarks, eye_indices)
    if points is None:
        return (None, None)
    h, w = frame.shape[:2]
    points = [(int(x), int(y)) for x, y in points]
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    min_x, max_x = (min(xs), max(xs))
    min_y, max_y = (min(ys), max(ys))
    eye_width = max_x - min_x
    if eye_width < 8:
        return (None, None)
    pad_x = int(0.3 * eye_width)
    pad_y = int(0.6 * eye_width)
    x1 = max(0, min_x - pad_x)
    x2 = min(w, max_x + pad_x)
    y1 = max(0, min_y - pad_y)
    y2 = min(h, max_y + pad_y)
    if x2 <= x1 or y2 <= y1:
        return (None, None)
    roi = frame[y1:y2, x1:x2]
    if roi.size == 0 or roi.shape[0] < 5 or roi.shape[1] < 5:
        return (None, None)
    return (roi, (x1, y1, x2, y2))

class EyeMonitor:
    """Eye crops use the eye head of the shared best.pt model."""

    def __init__(self, inference):
        self.inference = inference
        self.reset()

    def reset(self):
        self.open_ear_samples = (deque(maxlen=20), deque(maxlen=20))
        self.mark_missing()

    def mark_missing(self):
        self.closed_since = None
        self.last_closed_sample_at = None

    def _check_closure(self, frame, landmarks, result):
        predictions = (result.left_result, result.right_result)
        ratios = [eye_aspect_ratio(frame, landmarks, indices) if prediction is not None else None
                  for indices, prediction in zip((LEFT_EYE, RIGHT_EYE), predictions)]
        for ratio, prediction, samples in zip(ratios, predictions, self.open_ear_samples):
            if ratio is not None and prediction[0] == 'Open':
                samples.append(ratio)
        if any(prediction is None for prediction in predictions):
            return None
        if any(prediction[0] != 'Closed' for prediction in predictions):
            return False

        limits = [median(samples) * cfg.EYE_CLOSED_OPEN_EAR_FRACTION if len(samples) >= 3
                  else cfg.EYE_CLOSED_FALLBACK_EAR for samples in self.open_ear_samples]
        if all(ratio is not None and ratio <= limit for ratio, limit in zip(ratios, limits)):
            return True
        result.eyes_status = 'LID CHECK - UNCERTAIN'
        return None

    def update(self, frame, landmarks, head, result, now, display_frame=None):
        canvas = frame if display_frame is None else display_frame
        eye_start = time.perf_counter()
        if result.eye_tracking_allowed:
            left_eye, left_box = get_eye_roi(frame, landmarks, LEFT_EYE)
            right_eye, right_box = get_eye_roi(frame, landmarks, RIGHT_EYE)
            predictions = iter(self.inference.predict_eyes(
                [eye for eye in (left_eye, right_eye) if eye is not None]
            ))
            if left_eye is not None:
                result.left_result = next(predictions)
                result.left_eye_box = left_box
            if right_eye is not None:
                result.right_result = next(predictions)
                result.right_eye_box = right_box
            draw_eye_boxes(canvas, result)
            result.eyes_status = 'TRACKING' if result.left_result or result.right_result else 'ROI UNAVAILABLE'
            result.eyes_closed = self._check_closure(frame, landmarks, result)
        elif head.baseline_yaw is None:
            result.eyes_status = 'WAIT FOR POSE / CALIBRATE'
        elif not result.pose_valid:
            result.eyes_status = 'POSE UNAVAILABLE'
        elif result.relative_yaw is not None and abs(result.relative_yaw) > cfg.EYE_MAX_RELATIVE_YAW:
            result.eyes_status = 'SKIP - HEAD TURNED'
        else:
            result.eyes_status = 'SKIP - HEAD TILT'
        result.eye_ms = (time.perf_counter() - eye_start) * 1000.0

        if result.eyes_closed is True:
            if (self.last_closed_sample_at is None or
                    now - self.last_closed_sample_at > cfg.EYE_MAX_SAMPLE_GAP_SECONDS):
                self.closed_since = now
            self.last_closed_sample_at = now
            result.eye_closed_duration = now - self.closed_since
        else:
            self.mark_missing()
            result.eye_closed_duration = 0.0
