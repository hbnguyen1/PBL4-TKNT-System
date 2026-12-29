"""Temporal confirmation and rolling count for unified yawn detection."""
from collections import deque
import math

import torch

from . import config as cfg

MOUTH_LEFT_INNER = 78
MOUTH_RIGHT_INNER = 308
MOUTH_TOP = 13
MOUTH_BOTTOM = 14
MOUTH_TOP_LEFT = 82
MOUTH_BOTTOM_LEFT = 87
MOUTH_TOP_RIGHT = 312
MOUTH_BOTTOM_RIGHT = 317
_REQUIRED_MOUTH_LANDMARKS = max(
    MOUTH_LEFT_INNER,
    MOUTH_RIGHT_INNER,
    MOUTH_TOP,
    MOUTH_BOTTOM,
    MOUTH_TOP_LEFT,
    MOUTH_BOTTOM_LEFT,
    MOUTH_TOP_RIGHT,
    MOUTH_BOTTOM_RIGHT,
) + 1


def calculate_mar(frame, landmarks):
    """Return MediaPipe Mouth Aspect Ratio (MAR), or None when landmarks are unusable."""
    if frame is None or landmarks is None or len(landmarks) < _REQUIRED_MOUTH_LANDMARKS:
        return None
    shape = getattr(frame, "shape", None)
    if not shape or len(shape) < 2:
        return None
    height, width = int(shape[0]), int(shape[1])
    if width <= 0 or height <= 0:
        return None

    coords = {}
    for index in (
        MOUTH_LEFT_INNER,
        MOUTH_RIGHT_INNER,
        MOUTH_TOP,
        MOUTH_BOTTOM,
        MOUTH_TOP_LEFT,
        MOUTH_BOTTOM_LEFT,
        MOUTH_TOP_RIGHT,
        MOUTH_BOTTOM_RIGHT,
    ):
        point = landmarks[index]
        if point is None:
            return None
        px, py = float(point.x) * width, float(point.y) * height
        if not (math.isfinite(px) and math.isfinite(py)):
            return None
        coords[index] = (px, py)

    mouth_width = math.hypot(
        coords[MOUTH_RIGHT_INNER][0] - coords[MOUTH_LEFT_INNER][0],
        coords[MOUTH_RIGHT_INNER][1] - coords[MOUTH_LEFT_INNER][1],
    )
    if mouth_width <= 0.0:
        return None

    vertical_avg = (
        math.hypot(coords[MOUTH_TOP][0] - coords[MOUTH_BOTTOM][0], coords[MOUTH_TOP][1] - coords[MOUTH_BOTTOM][1])
        + math.hypot(coords[MOUTH_TOP_LEFT][0] - coords[MOUTH_BOTTOM_LEFT][0], coords[MOUTH_TOP_LEFT][1] - coords[MOUTH_BOTTOM_LEFT][1])
        + math.hypot(coords[MOUTH_TOP_RIGHT][0] - coords[MOUTH_BOTTOM_RIGHT][0], coords[MOUTH_TOP_RIGHT][1] - coords[MOUTH_BOTTOM_RIGHT][1])
    ) / 3.0
    return vertical_avg / mouth_width


def extract_open_mouth_confidence(predictions, class_names) -> float:
    """Extract highest 'open_mouth' detection score from raw predict_scene output."""
    if predictions is None or not isinstance(class_names, dict) or not class_names:
        return 0.0
    open_mouth_class = next(
        (int(index) for index, name in class_names.items() if name == "open_mouth"),
        -1,
    )
    if open_mouth_class < 0:
        return 0.0
    tensor = predictions[0] if isinstance(predictions, (list, tuple)) else predictions
    tensor_type = getattr(torch, "Tensor", None)
    if not isinstance(tensor_type, type) or not isinstance(tensor, tensor_type):
        return 0.0
    if tensor.ndim != 3:
        return 0.0
    with torch.no_grad():
        num_classes = len(class_names)
        features = 4 + num_classes
        if tensor.shape[1] == features and tensor.shape[2] != features:
            tensor = tensor.transpose(1, 2)
        if tensor.shape[2] < features or open_mouth_class >= num_classes:
            return 0.0
        cls_scores = tensor[0, :, 4:features]
        if float(cls_scores.max().item()) > 1.0 or float(cls_scores.min().item()) < 0.0:
            cls_scores = cls_scores.sigmoid()
        top_conf, top_class = cls_scores.max(dim=1)
        mask = top_class == open_mouth_class
        return float(top_conf[mask].max().item()) if bool(mask.any().item()) else 0.0


class MouthMonitor:
    def __init__(self):
        self.reset()

    def reset(self):
        self.mark_missing()
        self.confirmed_yawn_at = None
        self.completed_yawns = deque()
        self.recent_yawn_until = 0.0
        self.break_reminder_until = 0.0
        self.next_break_reminder_at = 0.0
        self.reminder_sent = False

    def mark_missing(self):
        """Invalidate consecutive samples while keeping a confirmed yawn pending."""
        self.mouth_open_since = None
        self.mouth_normal_since = None
        self.last_sample_at = None
        self.last_yawn_hit_at = None

    def update(self, yawn_prediction, result, now, *, open_mouth_conf=0.0, mar=None):
        result.yawn_label, result.yawn_confidence = yawn_prediction
        result.yawn_open_mouth_confidence = float(open_mouth_conf)
        result.mouth_mar = mar
        result.break_reminder_until = self.break_reminder_until
        if self.last_sample_at is not None and now - self.last_sample_at > cfg.YAWN_MAX_SAMPLE_GAP_SECONDS:
            self.mark_missing()
        self.last_sample_at = now

        cutoff = now - cfg.YAWN_WINDOW_SECONDS
        while self.completed_yawns and self.completed_yawns[0] <= cutoff:
            self.completed_yawns.popleft()
        if len(self.completed_yawns) < cfg.YAWN_REMINDER_COUNT:
            self.reminder_sent = False

        yawn_head_hit = (
            result.yawn_label == "yawn"
            and result.yawn_confidence >= cfg.YAWN_CONFIDENCE
        )
        open_mouth_hit = float(open_mouth_conf) >= cfg.YAWN_OPEN_MOUTH_CONFIDENCE
        mar_hit = mar is not None and float(mar) >= cfg.YAWN_MAR_THRESHOLD

        if yawn_head_hit or open_mouth_hit or mar_hit:
            self.mouth_normal_since = None
            if self.mouth_open_since is None:
                self.mouth_open_since = now
            self.last_yawn_hit_at = now
            result.mouth_duration = now - self.mouth_open_since
            if result.mouth_duration >= cfg.YAWN_MIN_DURATION:
                result.yawn_confirmed = self.confirmed_yawn_at is None
                self.confirmed_yawn_at = now
                self.recent_yawn_until = now + cfg.YAWN_DISPLAY_SECONDS
            return

        within_grace = (
            self.mouth_open_since is not None
            and self.last_yawn_hit_at is not None
            and now - self.last_yawn_hit_at <= cfg.YAWN_MISS_GRACE_SECONDS
        )
        if within_grace:
            result.mouth_duration = max(0.0, self.last_yawn_hit_at - self.mouth_open_since)
        else:
            self.mouth_open_since = None
            self.last_yawn_hit_at = None

        if result.yawn_confidence < cfg.YAWN_CONFIDENCE or result.yawn_label == "yawn":
            self.mouth_normal_since = None
            return
        if self.confirmed_yawn_at is None:
            return
        if self.mouth_normal_since is None:
            self.mouth_normal_since = now
        if now - self.mouth_normal_since < cfg.YAWN_REARM_SECONDS:
            return

        yawn_at = self.confirmed_yawn_at
        self.confirmed_yawn_at = None
        self.mouth_open_since = None
        self.last_yawn_hit_at = None
        self.mouth_normal_since = None
        if yawn_at <= cutoff:
            return
        self.completed_yawns.append(yawn_at)
        if (len(self.completed_yawns) >= cfg.YAWN_REMINDER_COUNT and
                not self.reminder_sent and now >= self.next_break_reminder_at):
            self.break_reminder_until = now + cfg.YAWN_BREAK_REMINDER_SECONDS
            result.break_reminder_until = self.break_reminder_until
            self.next_break_reminder_at = now + cfg.YAWN_WINDOW_SECONDS
            self.reminder_sent = True
