"""Temporal confirmation and rolling count for the shared model's yawn head."""
from collections import deque

from . import config as cfg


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

    def update(self, yawn_prediction, result, now):
        result.yawn_label, result.yawn_confidence = yawn_prediction
        if self.last_sample_at is not None and now - self.last_sample_at > cfg.YAWN_MAX_SAMPLE_GAP_SECONDS:
            self.mark_missing()
        self.last_sample_at = now

        cutoff = now - cfg.YAWN_WINDOW_SECONDS
        while self.completed_yawns and self.completed_yawns[0] <= cutoff:
            self.completed_yawns.popleft()
        if len(self.completed_yawns) < cfg.YAWN_REMINDER_COUNT:
            self.reminder_sent = False

        if result.yawn_confidence < cfg.YAWN_CONFIDENCE:
            self.mark_missing()
            return
        if result.yawn_label == "yawn":
            self.mouth_normal_since = None
            if self.mouth_open_since is None:
                self.mouth_open_since = now
            result.mouth_duration = now - self.mouth_open_since
            if result.mouth_duration >= cfg.YAWN_MIN_DURATION:
                result.yawn_confirmed = self.confirmed_yawn_at is None
                self.confirmed_yawn_at = now
                self.recent_yawn_until = now + cfg.YAWN_DISPLAY_SECONDS
            return

        self.mouth_open_since = None
        if self.confirmed_yawn_at is None:
            return
        if self.mouth_normal_since is None:
            self.mouth_normal_since = now
        if now - self.mouth_normal_since < cfg.YAWN_REARM_SECONDS:
            return

        yawn_at = self.confirmed_yawn_at
        self.confirmed_yawn_at = None
        self.mouth_normal_since = None
        if yawn_at <= cutoff:
            return
        self.completed_yawns.append(yawn_at)
        if (len(self.completed_yawns) >= cfg.YAWN_REMINDER_COUNT and
                not self.reminder_sent and now >= self.next_break_reminder_at):
            self.break_reminder_until = now + cfg.YAWN_BREAK_REMINDER_SECONDS
            self.next_break_reminder_at = now + cfg.YAWN_WINDOW_SECONDS
            self.reminder_sent = True
