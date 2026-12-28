"""Camera startup, verified first frame and ESP32-to-webcam fallback."""
import time
from dataclasses import dataclass
import cv2
from . import config as cfg
from .esp32 import create_capture


@dataclass
class CameraFrame:
    frame: object = None
    read_ms: float = 0.0
    switched: bool = False
    retry: bool = False


class CameraManager:
    """Own the capture handle and signal fallback so analysis can reset itself."""

    def __init__(self):
        self.cap = None
        self.pending_frame = None
        self.active_camera = None
        self.read_failures = 0
        self._last_wait_log = 0.0

    def open(self):
        if cfg.CAMERA_MODE not in ("AUTO", "ESP32", "LAPTOP"):
            raise ValueError('CAMERA_MODE must be "AUTO", "ESP32", or "LAPTOP".')
        if cfg.CAMERA_MODE in ("AUTO", "ESP32"):
            print("Trying ESP32-CAM:", cfg.STREAM_URL)
            self.cap, self.pending_frame = open_esp32_camera()
            if self.cap is not None:
                self.active_camera = "ESP32"
                print("ESP32-CAM connected and first frame received.")
        if self.cap is None and cfg.CAMERA_MODE in ("AUTO", "LAPTOP"):
            print("Trying laptop webcam index", cfg.LAPTOP_CAMERA_INDEX)
            self.cap, self.pending_frame = open_laptop_camera()
            if self.cap is not None:
                self.active_camera = "LAPTOP"
                print("Laptop webcam connected.")
        if self.cap is None:
            print(f"ERROR: Could not open camera in {cfg.CAMERA_MODE} mode.")
            return False
        print("Active camera:", self.active_camera)
        return True

    def read(self):
        started = time.perf_counter()
        if self.pending_frame is not None:
            ok, frame = True, self.pending_frame
            self.pending_frame = None
        else:
            ok, frame = self.cap.read()
        read_ms = (time.perf_counter() - started) * 1000.0
        if ok and frame is not None:
            if self.active_camera == "ESP32":
                frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
            self.read_failures = 0
            return CameraFrame(frame, read_ms)

        self.read_failures += 1
        if self.active_camera == "ESP32" and isinstance(self.cap, HttpMjpegCapture):
            # A temporary lack of a *new* frame is normal at 10-20 FPS.
            # Do not add another 40 ms delay to every missed read.
            now = time.monotonic()
            stats = self.cap.stats()
            if stats['frame_age'] is not None and stats['frame_age'] >= 0.5 and now - self._last_wait_log >= 10.0:
                print("[CAMERA] Waiting for fresh MJPEG frame (session preserved)...")
                self._last_wait_log = now
            return CameraFrame(read_ms=read_ms, retry=True)
        if cfg.CAMERA_MODE == "AUTO" and self.active_camera == "ESP32":
            if self.read_failures < cfg.CAMERA_READ_FAILURES_BEFORE_FALLBACK:
                print(f"ESP32-CAM frame read failed ({self.read_failures}/"
                      f"{cfg.CAMERA_READ_FAILURES_BEFORE_FALLBACK}); retrying...")
                time.sleep(0.05)
                return CameraFrame(read_ms=read_ms, retry=True)
            print("ESP32-CAM stream failed repeatedly. Switching to laptop webcam...")
            self.close()
            self.cap, frame = open_laptop_camera()
            if self.cap is not None and frame is not None:
                self.active_camera = "LAPTOP"
                self.read_failures = 0
                print("Laptop webcam connected. Look straight and press C to calibrate again.")
                return CameraFrame(frame, read_ms, switched=True)
        print(f"ERROR: Cannot read {self.active_camera} camera.")
        return CameraFrame(read_ms=read_ms)

    def close(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None

class HttpMjpegCapture:
    """Read ESP32 MJPEG in a worker thread without FFmpeg; reconnect on errors."""
    read_timeout = 4.5

    def __init__(self, url):
        import threading
        self.url = url
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.frame_ready = threading.Condition(self.lock)
        self.latest = None
        self.sequence = 0
        self.consumed = 0
        self.connected = False
        self.last_frame_at = None
        self.connections = 0
        self.interruptions = 0
        self.timeouts = 0
        self.worker = threading.Thread(target=self._loop, daemon=True)
        self.worker.start()

    def isOpened(self):
        return not self.stop_event.is_set()

    def set(self, prop, value):
        return False

    def read(self):
        # Wait briefly for a *fresh* frame instead of spinning on an empty slot.
        # The decoding thread is independent, so slow AI cannot block reception.
        with self.frame_ready:
            if self.latest is None or self.sequence == self.consumed:
                self.frame_ready.wait(timeout=0.005)
            if self.latest is None or self.sequence == self.consumed:
                return False, None
            self.consumed = self.sequence
            return True, self.latest.copy()

    def stats(self):
        with self.frame_ready:
            return dict(frames=self.sequence, connections=self.connections,
                        interruptions=self.interruptions, timeouts=self.timeouts,
                        frame_age=None if self.last_frame_at is None else time.monotonic() - self.last_frame_at)

    def release(self):
        self.stop_event.set()
        with self.frame_ready:
            self.frame_ready.notify_all()
        # Let the reader close its current response before releasing the capture.
        self.worker.join(timeout=self.read_timeout + 1.0)
        if self.worker.is_alive():
            print("[CAMERA] MJPEG reader still closing its HTTP response")

    def _loop(self):
        import urllib.request
        import numpy as np
        max_jpeg = 512 * 1024
        timeout = self.read_timeout
        # The ESP32 is a LAN device; avoid sending its stream through a system HTTP proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while not self.stop_event.is_set():
            try:
                request = urllib.request.Request(self.url, headers={"User-Agent": "PBL4-MJPEG/1.0", "Connection": "close"})
                with opener.open(request, timeout=timeout) as response:
                    with self.frame_ready:
                        self.connections += 1
                        self.connected = True
                    print(f"[CAMERA] MJPEG HTTP connected (connection #{self.connections})")
                    buffer = bytearray()
                    last_valid = time.monotonic()
                    while not self.stop_event.is_set():
                        # BufferedHTTPResponse.read(n) can block waiting for all n
                        # bytes; read1() returns available bytes without that delay.
                        chunk = response.read1(16384) if hasattr(response, "read1") else response.read(4096)
                        if not chunk:
                            raise ConnectionError("MJPEG connection closed")
                        buffer.extend(chunk)
                        while True:
                            start = buffer.find(b"\xff\xd8")
                            if start < 0:
                                del buffer[:-1]  # Keep a possible split SOI marker.
                                break
                            if start:
                                del buffer[:start]
                            end = buffer.find(b"\xff\xd9", 2)
                            if end < 0:
                                if len(buffer) > max_jpeg:
                                    del buffer[:2]  # Corrupt frame: seek next JPEG marker.
                                    continue
                                break
                            jpeg = bytes(buffer[:end + 2])
                            del buffer[:end + 2]
                            if len(jpeg) > max_jpeg:
                                continue
                            frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
                            if frame is not None and frame.size:
                                with self.frame_ready:
                                    self.latest = frame
                                    self.sequence += 1
                                    last_valid = self.last_frame_at = time.monotonic()
                                    self.frame_ready.notify_all()
                        if time.monotonic() - last_valid >= timeout:
                            raise TimeoutError("HTTP bytes received but no complete JPEG decoded")
            except Exception as exc:
                if not self.stop_event.is_set():
                    with self.frame_ready:
                        self.interruptions += 1
                        if isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError):
                            self.timeouts += 1
                    print(f"[CAMERA] MJPEG interrupted ({type(exc).__name__}: {exc}); "
                          f"reconnecting (interruptions={self.interruptions}, timeouts={self.timeouts})")
            finally:
                with self.frame_ready:
                    self.connected = False
                    self.latest = None
            self.stop_event.wait(0.2)


def open_esp32_camera():
    camera = HttpMjpegCapture(cfg.STREAM_URL)
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        ok, frame = camera.read()
        if ok:
            return camera, frame
        time.sleep(0.05)
    camera.release()
    return None, None

def open_laptop_camera():
    """Try common Windows webcam backends and return the first valid frame."""
    backends = []
    if hasattr(cv2, 'CAP_DSHOW'):
        backends.append(cv2.CAP_DSHOW)
    if hasattr(cv2, 'CAP_MSMF'):
        backends.append(cv2.CAP_MSMF)
    backends.append(cv2.CAP_ANY)
    tried = set()
    for backend in backends:
        if backend in tried:
            continue
        tried.add(backend)
        camera = None
        try:
            camera = create_capture(cfg.LAPTOP_CAMERA_INDEX, backend)
            if not camera.isOpened():
                camera.release()
                continue
            camera.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            camera.set(cv2.CAP_PROP_FPS, cfg.CAMERA_TARGET_FPS)
            camera.set(cv2.CAP_PROP_FRAME_WIDTH, cfg.LAPTOP_CAMERA_WIDTH)
            camera.set(cv2.CAP_PROP_FRAME_HEIGHT, cfg.LAPTOP_CAMERA_HEIGHT)
            camera.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            for _ in range(12):
                ret, first_frame = camera.read()
                if ret and first_frame is not None:
                    return (camera, first_frame)
                time.sleep(0.1)
        except Exception as exc:
            print(f'Laptop camera backend error: {exc}')
        if camera is not None:
            camera.release()
    return (None, None)
