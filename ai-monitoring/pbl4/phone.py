"""Confirm phone use from scene predictions produced by the shared model."""
from __future__ import annotations
from time import monotonic
import cv2
import numpy as np
import torch
import torchvision

from . import config as cfg

def _yolo11_nms(prediction, *, phone_class, phone_confidence, iou_thres=0.45, max_det=100, num_classes=7):
    if isinstance(prediction, (list, tuple)):
        prediction = prediction[0]
    if prediction.ndim == 3 and prediction.shape[1] < prediction.shape[2]:
        prediction = prediction.transpose(1, 2)
    outputs = [torch.zeros((0, 6), device=prediction.device)] * prediction.shape[0]
    for xi, x in enumerate(prediction):
        boxes_xywh = x[:, :4]
        cls_scores = x[:, 4:4 + num_classes]
        if cls_scores.max() > 1.0 or cls_scores.min() < 0.0:
            cls_scores = cls_scores.sigmoid()
        conf, j = cls_scores.max(1, keepdim=True)
        is_phone = j == phone_class
        # The phone setting should not change which other scene boxes are shown.
        mask = ((is_phone & (conf > phone_confidence)) | (~is_phone & (conf > 0.22))).squeeze(1)
        if not mask.any():
            continue
        boxes_xywh = boxes_xywh[mask]
        conf = conf[mask]
        j = j[mask]
        x1 = boxes_xywh[:, 0] - boxes_xywh[:, 2] / 2
        y1 = boxes_xywh[:, 1] - boxes_xywh[:, 3] / 2
        x2 = boxes_xywh[:, 0] + boxes_xywh[:, 2] / 2
        y2 = boxes_xywh[:, 1] + boxes_xywh[:, 3] / 2
        boxes_xyxy = torch.stack([x1, y1, x2, y2], dim=1)
        c = j.float() * 7680
        keep = torchvision.ops.nms(boxes_xyxy + c, conf.squeeze(1), iou_thres)[:max_det]
        outputs[xi] = torch.cat([boxes_xyxy[keep], conf[keep], j[keep].float()], dim=1)
    return outputs

class PhoneUseDetector:

    def __init__(self, inference, conf=cfg.PHONE_CONFIDENCE, infer_every=3, required_hits=3, *,
                 mirror_predict=None, bright_predict=None):
        self.names = inference.names
        self.mirror_predict = mirror_predict
        self.bright_predict = bright_predict
        if bright_predict is not None:
            self.bright_lut = np.array([round(255 * (value / 255) ** 0.6) for value in range(256)],
                                       dtype=np.uint8)
        self.conf = float(conf)
        self.phone_class = next((index for index, name in self.names.items() if name == 'phone'), -1)
        self.infer_every = max(1, int(infer_every))
        self.required_hits = int(required_hits)
        self.cached_boxes = []
        self.clear_history()

    def update(self, frame: np.ndarray, predictions, geometry, now=None, *, driver_qr_visible=False):
        """Return whether this sample confirms phone use."""
        if driver_qr_visible:
            self.waiting_for_qr_phone = True
            self.phone_clear_since = self.last_phone_clear_sample_at = None
            self._reset_streak()
            self.phone_confirmed = False
        self.frame_count += 1
        h, w = frame.shape[:2]
        if (self.frame_count - 1) % self.infer_every:
            return False
        now = monotonic() if now is None else now
        boxes = self._read_boxes(predictions, geometry, w, h)
        has_phone = any(box[5] == 'phone' for box in boxes)
        if self.mirror_predict is not None and not has_phone and not driver_qr_visible:
            mirrored, _, mirror_geometry = self.mirror_predict(cv2.flip(frame, 1))
            mirror_boxes = self._read_boxes(mirrored, mirror_geometry, w, h, mirrored=True)
            boxes.extend(mirror_boxes)
            has_phone = bool(mirror_boxes)
        unadjusted_hit = has_phone
        if self.bright_predict is not None and not has_phone and not self.waiting_for_qr_phone:
            brighter, _, bright_geometry = self.bright_predict(cv2.LUT(frame, self.bright_lut))
            bright_boxes = [box for box in self._read_boxes(brighter, bright_geometry, w, h)
                            if box[5] == 'phone']
            boxes.extend(bright_boxes)
            has_phone = bool(bright_boxes)
        self.cached_boxes = boxes
        if self.waiting_for_qr_phone:
            self._check_qr_phone_clear(has_phone or driver_qr_visible, now)
        elif not has_phone:
            if (self.phone_since is None or self.missed_sample or
                    now - self.last_phone_seen_at > cfg.PHONE_SINGLE_MISS_MAX_GAP_SECONDS):
                self._reset_streak()
            else:
                self.missed_sample = True
        else:
            max_gap = (cfg.PHONE_SINGLE_MISS_MAX_GAP_SECONDS if self.missed_sample
                       else cfg.PHONE_MAX_SAMPLE_GAP_SECONDS)
            if self.phone_since is None or now - self.last_phone_seen_at > max_gap:
                self._reset_streak()
                self.phone_since = now
            self.last_phone_seen_at = now
            self.missed_sample = False
            self.phone_hits += 1
            self.unadjusted_phone_seen |= unadjusted_hit
        # Require a fresh detection and at least one hit outside the bright fallback.
        self.phone_confirmed = (has_phone and self.unadjusted_phone_seen and self.phone_since is not None
                                and self.phone_hits >= self.required_hits
                                and now - self.phone_since >= cfg.PHONE_CONFIRM_SECONDS)
        return self.phone_confirmed

    def _read_boxes(self, predictions, geometry, width, height, *, mirrored=False):
        ratio, pad_x, pad_y = geometry
        dets = _yolo11_nms(predictions, phone_class=self.phone_class, phone_confidence=self.conf,
                           num_classes=len(self.names))
        if not dets or dets[0] is None or len(dets[0]) == 0:
            return []
        boxes = []
        for row in dets[0].detach().cpu().numpy():
            x1, y1, x2, y2, conf, cls_id = row.tolist()
            cls_name = self.names.get(int(cls_id), str(int(cls_id)))
            # Filter after class selection so ignored scores cannot turn into phone boxes.
            if cls_name in ('cigarette', 'drink_or_food') or (mirrored and cls_name != 'phone'):
                continue
            x1 = int(np.clip((x1 - pad_x) / ratio, 0, width - 1))
            x2 = int(np.clip((x2 - pad_x) / ratio, 0, width - 1))
            y1 = int(np.clip((y1 - pad_y) / ratio, 0, height - 1))
            y2 = int(np.clip((y2 - pad_y) / ratio, 0, height - 1))
            if x2 <= x1 or y2 <= y1:
                continue
            if mirrored:
                x1, x2 = width - 1 - x2, width - 1 - x1
            boxes.append((x1, y1, x2, y2, float(conf), cls_name))
        return boxes

    def _check_qr_phone_clear(self, blocked, now):
        if blocked:
            self.phone_clear_since = self.last_phone_clear_sample_at = None
            return
        if (self.last_phone_clear_sample_at is None
                or now - self.last_phone_clear_sample_at > cfg.PHONE_MAX_SAMPLE_GAP_SECONDS):
            self.phone_clear_since = now
        self.last_phone_clear_sample_at = now
        if now - self.phone_clear_since >= cfg.PHONE_QR_CLEAR_SECONDS:
            self.waiting_for_qr_phone = False

    def debug_status(self, now):
        confidence = max((box[4] for box in self.cached_boxes if box[5] == 'phone'), default=None)
        if self.waiting_for_qr_phone:
            phase = 'QR_WAIT'
        elif self.phone_confirmed:
            phase = 'CONFIRMED'
        elif confidence is not None:
            phase = 'HOLD'
        else:
            phase = 'NOT_DETECTED'
        score = f"{confidence:.0%}" if confidence is not None else "none"
        duration = 0.0 if self.phone_since is None else max(0.0, now - self.phone_since)
        details = (f"box={score} threshold={self.conf:.0%} hits={self.phone_hits}/{self.required_hits} "
                   f"time={duration:.2f}/{cfg.PHONE_CONFIRM_SECONDS:g}s")
        return phase, confidence is not None, details

    def active_alerts(self):
        return ['PHONE USE'] if self.phone_confirmed else []

    def clear_history(self, *, wait_for_qr_phone=False):
        self.waiting_for_qr_phone = wait_for_qr_phone
        self.phone_clear_since = self.last_phone_clear_sample_at = None
        self.frame_count = 0
        self.cached_boxes.clear()
        self.last_phone_seen_at = None
        self._reset_streak()
        self.phone_confirmed = False

    def _reset_streak(self):
        self.phone_since = None
        self.phone_hits = 0
        self.missed_sample = False
        self.unadjusted_phone_seen = False

    def draw(self, frame: np.ndarray):
        h, w = frame.shape[:2]
        for x1, y1, x2, y2, conf, cls_name in self.cached_boxes:
            if cls_name == 'phone' and self.waiting_for_qr_phone:
                continue
            color = (0, 0, 255) if cls_name in ('phone', 'closed_eyes') else (0, 220, 0)
            cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
            cv2.putText(frame, f'{cls_name} {conf:.2f}', (x1, max(16, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.48, color, 1, cv2.LINE_AA)
        alerts = self.active_alerts()
        if alerts:
            alert_text = 'ALERT: ' + ' + '.join(alerts)
            pos = (10, min(182, max(140, h - 92))) if w < 460 else (max(10, w - 240), 45)
            scale = 0.44 if w < 460 else 0.5
            cv2.putText(frame, alert_text, pos, cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 255), 2, cv2.LINE_AA)
