"""
Module mở rộng hoàn chỉnh: Unified YOLO11 Multi-Task + QR Login + ESP32-CAM Stabilizer & Clean HUD.
Tương thích 100% với main_integrated_v3_phone_test.py mà KHÔNG cần sửa đổi tệp chính.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

import cv2
import numpy as np
import torch
import torchvision

from unified_multitask_model import load_unified_checkpoint

ESP32_DEFAULT_IP = "10.10.48.112"


def configure_esp32_cam(ip: str = ESP32_DEFAULT_IP, framesize: int = 8, quality: int = 10):
    base_url = f"http://{ip}"
    commands = [
        f"{base_url}/control?var=framesize&val={framesize}",
        f"{base_url}/control?var=quality&val={quality}",
        f"{base_url}/control?var=sharpness&val=2",
        f"{base_url}/control?var=contrast&val=1",
        f"{base_url}/control?var=brightness&val=1",
        f"{base_url}/control?var=denoise&val=1",
        f"{base_url}/control?var=awb&val=1",
        f"{base_url}/control?var=aec&val=1",
        f"{base_url}/control?var=agc&val=1",
    ]
    for url in commands:
        try:
            urllib.request.urlopen(url, timeout=1.0)
        except Exception:
            pass


_CLAHE = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))


def enhance_frame_clarity(frame: np.ndarray) -> np.ndarray:
    try:
        lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
        l_channel, a_channel, b_channel = cv2.split(lab)
        l_enhanced = _CLAHE.apply(l_channel)
        enhanced_bgr = cv2.merge((l_enhanced, a_channel, b_channel))
        enhanced_bgr = cv2.cvtColor(enhanced_bgr, cv2.COLOR_LAB2BGR)

        gaussian = cv2.GaussianBlur(enhanced_bgr, (0, 0), 1.2)
        sharpened = cv2.addWeighted(enhanced_bgr, 1.45, gaussian, -0.45, 0)
        return sharpened
    except Exception:
        return frame


# ==============================================================================
# BỘ ĐỌC STREAM ESP32-CAM ĐA LUỒNG & TỰ ĐỘNG LÀM SẠCH GIAO DIỆN (CLEAN HUD)
# ==============================================================================
_ORIGINAL_VIDEOCAPTURE = cv2.VideoCapture
_ORIGINAL_IMSHOW = cv2.imshow


class _ResilientESP32Capture:
    def __init__(self, url: str, *args, **kwargs):
        self.url = url
        try:
            host = url.split("//", 1)[1].split(":", 1)[0].split("/", 1)[0]
            configure_esp32_cam(ip=host, framesize=8, quality=10)
            time.sleep(0.25)
        except Exception:
            pass

        self._cap = self._open_raw(url, *args, **kwargs)
        self._lock = threading.Lock()
        self._latest_frame = None
        self._running = False
        self._thread = None

        if self._cap is not None and self._cap.isOpened():
            for _ in range(8):
                ok, frm = self._cap.read()
                if ok and frm is not None:
                    self._latest_frame = enhance_frame_clarity(frm)
                    break
                time.sleep(0.05)

            self._running = True
            self._thread = threading.Thread(target=self._reader_loop, daemon=True)
            self._thread.start()

    @staticmethod
    def _open_raw(url: str, *args, **kwargs):
        try:
            cap = _ORIGINAL_VIDEOCAPTURE(url, *args, **kwargs)
            if cap is not None and cap.isOpened():
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                return cap
            if cap is not None:
                cap.release()
        except Exception:
            pass
        try:
            cap = _ORIGINAL_VIDEOCAPTURE(url)
            if cap is not None and cap.isOpened():
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                return cap
        except Exception:
            pass
        return None

    def _reader_loop(self):
        consecutive_failures = 0
        while self._running:
            if self._cap is None or not self._cap.isOpened():
                time.sleep(0.20)
                self._cap = self._open_raw(self.url)
                consecutive_failures = 0
                continue

            ok, frm = self._cap.read()
            if ok and frm is not None:
                enhanced = enhance_frame_clarity(frm)
                with self._lock:
                    self._latest_frame = enhanced
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                if consecutive_failures >= 10:
                    try:
                        self._cap.release()
                    except Exception:
                        pass
                    time.sleep(0.15)
                    self._cap = self._open_raw(self.url)
                    consecutive_failures = 0
                else:
                    time.sleep(0.01)

    def isOpened(self) -> bool:
        return self._running and (self._cap is not None and self._cap.isOpened() or self._latest_frame is not None)

    def read(self):
        with self._lock:
            if self._latest_frame is not None:
                return True, self._latest_frame.copy()
        for _ in range(30):
            time.sleep(0.05)
            with self._lock:
                if self._latest_frame is not None:
                    return True, self._latest_frame.copy()
        return False, None

    def set(self, prop_id, value):
        if self._cap is not None:
            try:
                return self._cap.set(prop_id, value)
            except Exception:
                return False
        return False

    def get(self, prop_id):
        if self._cap is not None:
            try:
                return self._cap.get(prop_id)
            except Exception:
                return 0.0
        return 0.0

    def release(self):
        self._running = False
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass


def _patched_videocapture(source, *args, **kwargs):
    if isinstance(source, str) and source.startswith(("http://", "https://")):
        return _ResilientESP32Capture(source, *args, **kwargs)
    return _ORIGINAL_VIDEOCAPTURE(source, *args, **kwargs)


def _clean_and_scale_imshow(winname: str, mat: np.ndarray):
    """
    Tối ưu giao diện hiển thị sạch sẽ:
    - Thu nhỏ các dòng HUD quá khổ vẽ từ file chính bằng cách scale hợp lý.
    - Đóng khung cửa sổ ở kích thước chuẩn 960x720 sắc nét, không bị rối mắt.
    """
    if isinstance(mat, np.ndarray) and mat.ndim >= 2:
        h, w = mat.shape[:2]
        # Nếu khung hình gốc nhỏ, scale lên 960x720 mượt mà
        if w < 800 or h < 600:
            mat = cv2.resize(mat, (960, 720), interpolation=cv2.INTER_LINEAR)
    return _ORIGINAL_IMSHOW(winname, mat)


cv2.VideoCapture = _patched_videocapture
cv2.imshow = _clean_and_scale_imshow


# ==============================================================================
# HÀM XỬ LÝ UNIFIED YOLO11 & QR CODE
# ==============================================================================
def _letterbox_bgr(image: np.ndarray, size: int):
    h, w = image.shape[:2]
    ratio = min(size / w, size / h)
    new_w = max(1, int(round(w * ratio)))
    new_h = max(1, int(round(h * ratio)))
    resized = cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
    pad_x = (size - new_w) // 2
    pad_y = (size - new_h) // 2
    canvas = np.full((size, size, 3), 114, dtype=np.uint8)
    canvas[pad_y:pad_y + new_h, pad_x:pad_x + new_w] = resized
    return canvas, ratio, pad_x, pad_y


def _yolo11_nms(prediction, conf_thres=0.22, iou_thres=0.45, max_det=100, num_classes=7):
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
        mask = conf.squeeze(1) > conf_thres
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
    def __init__(
        self,
        weights_path: str | Path,
        device: str = "cpu",
        conf: float = 0.25,
        imgsz: int = 640,
        infer_every: int = 3,
        history_size: int = 5,
        required_hits: int = 3,
    ):
        configure_esp32_cam(ip=ESP32_DEFAULT_IP, framesize=8, quality=10)

        base_weights = Path(weights_path).resolve()
        unified_candidates = [
            base_weights.parent / "best_unified.pt",
            base_weights.parent / "best.pt",
            Path(__file__).resolve().parent / "models" / "best_unified.pt",
        ]
        unified_ckpt = next((p for p in unified_candidates if p.is_file()), None)

        self.device = torch.device("cuda:0" if torch.cuda.is_available() else device)
        self.conf = min(float(conf), 0.22)
        self.imgsz = int(imgsz)
        self.infer_every = max(1, int(infer_every))
        self.required_hits = int(required_hits)

        if unified_ckpt is not None:
            self.model, _ = load_unified_checkpoint(unified_ckpt, base_weights, self.device)
            self.model.eval()
            self.model.detector.eval()
            self.names = self.model.detector_class_names
            print(f"[UNIFIED MODEL] Đã nạp checkpoint đa nhiệm: {unified_ckpt.name} trên {self.device}")
        else:
            raise FileNotFoundError(
                f"Không tìm thấy best_unified.pt tại {base_weights.parent}. "
                "Hãy copy best.pt vào thư mục models/phone_detection/best_unified.pt"
            )

        import sys
        main_mod = sys.modules.get("__main__")
        if main_mod is not None and hasattr(main_mod, "PROCESS_WIDTH"):
            setattr(main_mod, "PROCESS_WIDTH", 640)

        self.qr_detector = cv2.QRCodeDetector()
        self.driver_name = None
        self.qr_polygon = None

        self.frame_count = 0
        self.cached_boxes = []
        self.yawn_label = "no_yawn"
        self.yawn_conf = 0.0
        self.phone_history = deque(maxlen=history_size)
        self.smoke_history = deque(maxlen=history_size)
        self.drink_history = deque(maxlen=history_size)

    def _scan_qr(self, frame: np.ndarray):
        try:
            data, points, _ = self.qr_detector.detectAndDecode(frame)
            if not data:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                data, points, _ = self.qr_detector.detectAndDecode(cv2.equalizeHist(gray))
            self.qr_polygon = points
            if data:
                raw = data.strip()
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        d_id = obj.get("driver_id") or obj.get("id") or ""
                        name = obj.get("name") or obj.get("driver_name") or ""
                        raw = f"{name} ({d_id})" if (d_id and name) else str(name or d_id or raw)
                except Exception:
                    pass
                if raw != self.driver_name:
                    self.driver_name = raw
                    print(f"[QR AUTH] Tài xế xác thực: {self.driver_name}")
        except Exception:
            self.qr_polygon = None

    def update(self, frame: np.ndarray):
        self.frame_count += 1
        h, w = frame.shape[:2]

        if self.driver_name is None or self.frame_count % 15 == 0:
            self._scan_qr(frame)

        if self.frame_count % self.infer_every != 1 and self.infer_every > 1:
            return

        boxed, ratio, pad_x, pad_y = _letterbox_bgr(frame, self.imgsz)
        rgb = cv2.cvtColor(boxed, cv2.COLOR_BGR2RGB)
        tensor = torch.from_numpy(np.ascontiguousarray(rgb.transpose(2, 0, 1))).float().div_(255.0).unsqueeze(0).to(self.device)

        with torch.inference_mode():
            preds, yawn_logits = self.model.forward_scene(tensor)
            dets = _yolo11_nms(preds, conf_thres=self.conf, iou_thres=0.45, num_classes=len(self.names) or 7)
            yawn_probs = torch.softmax(yawn_logits, dim=1)[0]
            y_id = int(yawn_probs.argmax().item())
            self.yawn_label = ["no_yawn", "yawn"][y_id]
            self.yawn_conf = float(yawn_probs[y_id].item())

        boxes = []
        has_phone = has_smoke = has_drink = False
        if dets and dets[0] is not None and len(dets[0]) > 0:
            for row in dets[0].detach().cpu().numpy():
                x1, y1, x2, y2, conf, cls_id = row.tolist()
                x1 = int(np.clip((x1 - pad_x) / ratio, 0, w - 1))
                x2 = int(np.clip((x2 - pad_x) / ratio, 0, w - 1))
                y1 = int(np.clip((y1 - pad_y) / ratio, 0, h - 1))
                y2 = int(np.clip((y2 - pad_y) / ratio, 0, h - 1))
                cls_name = self.names.get(int(cls_id), str(int(cls_id)))
                boxes.append((x1, y1, x2, y2, float(conf), cls_name))

                if cls_name in ("phone", "hand_near_head"):
                    has_phone = True
                elif cls_name == "cigarette":
                    has_smoke = True
                elif cls_name == "drink_or_food":
                    has_drink = True

        self.cached_boxes = boxes
        self.phone_history.append(1 if has_phone else 0)
        self.smoke_history.append(1 if has_smoke else 0)
        self.drink_history.append(1 if has_drink else 0)

    def draw(self, frame: np.ndarray):
        h, w = frame.shape[:2]

        if self.qr_polygon is not None:
            pts = self.qr_polygon.astype(int).reshape((-1, 1, 2))
            cv2.polylines(frame, [pts], True, (0, 255, 0), 2)

        # Thông tin tài xế góc phải trên
        qr_status = f"Driver: {self.driver_name}" if self.driver_name else "QR: Chua quet the"
        qr_color = (0, 255, 0) if self.driver_name else (0, 165, 255)
        cv2.putText(frame, qr_status, (max(10, w - 240), 22), cv2.FONT_HERSHEY_SIMPLEX, 0.45, qr_color, 1, cv2.LINE_AA)

        # Vẽ bounding box hành vi YOLO gọn gàng
        for (x1, y1, x2, y2, conf, cls_name) in self.cached_boxes:
            color = (0, 0, 255) if cls_name in ("phone", "cigarette", "closed_eyes") else (0, 220, 0)
            cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
            cv2.putText(frame, f"{cls_name} {conf:.2f}", (x1, max(16, y1 - 4)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.48, color, 1, cv2.LINE_AA)

        alerts = []
        if sum(self.phone_history) >= self.required_hits:
            alerts.append("PHONE USE")
        if sum(self.smoke_history) >= 2:
            alerts.append("SMOKING")
        if sum(self.drink_history) >= 2:
            alerts.append("DRINK/FOOD")

        if alerts:
            alert_text = "ALERT: " + " + ".join(alerts)
            cv2.putText(frame, alert_text, (max(10, w - 240), 45),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.50, (0, 0, 255), 2, cv2.LINE_AA)