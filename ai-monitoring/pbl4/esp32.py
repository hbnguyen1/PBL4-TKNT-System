"""Threaded ESP32 capture and image enhancement, extracted from the phone module."""
import threading
import time
import urllib.request
import cv2
import numpy as np
from . import config as cfg

_ORIGINAL_VIDEOCAPTURE = cv2.VideoCapture
_CLAHE = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))

def configure_esp32_cam(ip: str | None = None, framesize: int = 8, quality: int = 10):
    ip = ip or cfg.ESP32_IP
    base_url = f'http://{ip}'
    commands = [f'{base_url}/control?var=framesize&val={framesize}', f'{base_url}/control?var=quality&val={quality}', f'{base_url}/control?var=sharpness&val=2', f'{base_url}/control?var=contrast&val=1', f'{base_url}/control?var=brightness&val=1', f'{base_url}/control?var=denoise&val=1', f'{base_url}/control?var=awb&val=1', f'{base_url}/control?var=aec&val=1', f'{base_url}/control?var=agc&val=1']
    for url in commands:
        try:
            urllib.request.urlopen(url, timeout=1.0)
        except Exception:
            pass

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

class ResilientESP32Capture:

    def __init__(self, url: str, *args, **kwargs):
        self.url = url
        try:
            host = url.split('//', 1)[1].split(':', 1)[0].split('/', 1)[0]
            configure_esp32_cam(ip=host, framesize=8, quality=10)
            time.sleep(0.25)
        except Exception:
            pass
        self._cap = self._open_raw(url, *args, **kwargs)
        self._lock = threading.Lock()
        self._latest_frame = None
        self._sequence = 0
        self._consumed_sequence = -1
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
                time.sleep(0.2)
                self._cap = self._open_raw(self.url)
                consecutive_failures = 0
                continue
            ok, frm = self._cap.read()
            if ok and frm is not None:
                enhanced = enhance_frame_clarity(frm)
                with self._lock:
                    self._latest_frame = enhanced
                    self._sequence += 1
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
        # Never report the same buffered image as a new camera frame. Besides
        # inflating FPS, that previously advanced timers on a frozen stream.
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            with self._lock:
                if self._latest_frame is not None and self._sequence != self._consumed_sequence:
                    self._consumed_sequence = self._sequence
                    return True, self._latest_frame.copy()
            if not self._running:
                break
            time.sleep(0.002)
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

def create_capture(source, *args, **kwargs):
    if isinstance(source, str) and source.startswith(('http://', 'https://')):
        return ResilientESP32Capture(source, *args, **kwargs)
    return _ORIGINAL_VIDEOCAPTURE(source, *args, **kwargs)
