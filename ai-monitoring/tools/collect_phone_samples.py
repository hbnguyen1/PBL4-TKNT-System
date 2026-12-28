"""Record unannotated phone-test clips while running the normal PBL4 application."""

import argparse
from datetime import datetime
import math
from pathlib import Path
from queue import Empty, Queue
import sys
from threading import Event, Thread
from time import monotonic


CASES = {"1": "qr", "2": "phone", "3": "negative"}
MAX_FRAME_GAP_SECONDS = 0.5
MAX_CLIP_FPS = 30


class Clip:
    def __init__(self, path, fps, seconds):
        self.path = path
        self.fps = fps
        self.seconds = seconds
        self.frames = Queue(maxsize=3)
        self.stopping = Event()
        self.first_at = None
        self.last_at = None
        self.source = None
        self.shape = None
        self.last_offered_slot = -1
        self.thread = Thread(target=self.write, name="phone-clip-writer", daemon=True)
        self.thread.start()

    def observe(self, frame, source, now):
        if self.stopping.is_set():
            return
        if self.first_at is not None:
            if now - self.first_at >= self.seconds:
                self.stopping.set()
                return
            if now - self.last_at > MAX_FRAME_GAP_SECONDS:
                print("[COLLECT] Camera paused. Finalizing the recorded section.", flush=True)
                self.stopping.set()
                return
        if frame is None:
            return
        if self.first_at is None:
            self.first_at = now
            self.source = source
            self.shape = frame.shape
        if source != self.source or frame.shape != self.shape:
            print("[COLLECT] Camera source or resolution changed. Finalizing the clip.", flush=True)
            self.stopping.set()
            return
        self.last_at = now
        slot = int((now - self.first_at) * self.fps)
        if slot <= self.last_offered_slot or self.frames.full():
            return
        # The preview draws into the original frame immediately after this call.
        self.frames.put_nowait((slot, frame.copy()))
        self.last_offered_slot = slot

    def write(self):
        import cv2

        temporary = self.path.with_suffix(".partial.avi")
        writer = None
        previous = None
        last_slot = -1
        filled = 0
        try:
            while not self.stopping.is_set() or not self.frames.empty():
                try:
                    slot, frame = self.frames.get(timeout=0.1)
                except Empty:
                    continue
                if writer is None:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    height, width = frame.shape[:2]
                    writer = cv2.VideoWriter(str(temporary), cv2.VideoWriter_fourcc(*"FFV1"),
                                             self.fps, (width, height))
                    if not writer.isOpened():
                        raise OSError("OpenCV could not open an FFV1 video writer")
                    print(f"[COLLECT] Recording {self.path.name}", flush=True)
                missing = slot - last_slot - 1
                if missing / self.fps > MAX_FRAME_GAP_SECONDS:
                    print("[COLLECT] Video writer fell behind. Finalizing the recorded section.", flush=True)
                    self.stopping.set()
                    break
                # Keep clip time aligned with the camera clock at a constant FPS.
                for _ in range(missing):
                    writer.write(previous)
                filled += missing
                writer.write(frame)
                previous, last_slot = frame, slot
            if writer is not None:
                writer.release()
                writer = None
            if last_slot >= 0:
                temporary.replace(self.path)
                print(f"[COLLECT] Saved {self.path} ({(last_slot + 1) / self.fps:.2f}s, "
                      f"{filled} repeated frames)", flush=True)
        except (OSError, cv2.error) as exc:
            print(f"[COLLECT] Could not save clip: {exc}", file=sys.stderr, flush=True)
        finally:
            self.stopping.set()
            if writer is not None:
                writer.release()
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                print(f"[COLLECT] Could not remove unfinished clip: {exc}", file=sys.stderr, flush=True)


class Collector:
    def __init__(self, output, fps, seconds):
        self.output = output
        self.fps = fps
        self.seconds = seconds
        self.clip = None

    def handle_key(self, key, source):
        if key == "0":
            if self.clip is not None:
                self.clip.stopping.set()
            return
        if key not in CASES:
            return
        if self.clip is not None and self.clip.thread.is_alive():
            print("[COLLECT] A clip is already recording or finalizing. Press 0 to finish it.", flush=True)
            return
        filename = f"{datetime.now():%Y%m%d-%H%M%S-%f}_{source.lower()}_{CASES[key]}.avi"
        self.clip = Clip(self.output / filename, self.fps, self.seconds)

    def observe(self, frame, source):
        if self.clip is not None:
            self.clip.observe(frame, source, monotonic())

    def close(self):
        if self.clip is not None:
            self.clip.stopping.set()
            self.clip.thread.join(timeout=5)
            if self.clip.thread.is_alive():
                print("[COLLECT] Video writer did not finalize before exit.", file=sys.stderr, flush=True)


def poll_console_key():
    import msvcrt

    if not msvcrt.kbhit():
        return ""
    key = msvcrt.getwch()
    if key in ("\x00", "\xe0"):
        msvcrt.getwch()
        return ""
    return key


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="In the PowerShell console, press 1 for QR, 2 for phone use, "
               "3 for a no-phone example, or 0 to finish the clip. "
               "Pass normal main.py options, such as --camera ESP32 --web-stream, on the same command.",
        allow_abbrev=False,
    )
    parser.add_argument("--output", type=Path, default=Path.home() / "Videos" / "PBL4-phone-samples")
    parser.add_argument("--seconds", type=float, default=20.0, help="Maximum duration of each clip")
    parser.add_argument("--fps", type=int, default=12, help="Constant frame rate for saved clips (1-30)")
    args, pbl4_args = parser.parse_known_args(argv)
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        parser.error("--seconds must be positive")
    if not 1 <= args.fps <= MAX_CLIP_FPS:
        parser.error(f"--fps must be between 1 and {MAX_CLIP_FPS}")

    if sys.platform != "win32":
        parser.error("Recording hotkeys require a Windows console")

    import main as pbl4_main
    from pbl4 import realtime

    collector = Collector(args.output.expanduser().resolve(), args.fps, args.seconds)
    original_camera = realtime.CameraManager

    class RecordingCamera(original_camera):
        def read(self):
            capture = super().read()
            collector.handle_key(poll_console_key(), self.active_camera)
            collector.observe(capture.frame, self.active_camera)
            return capture

    print(f"[COLLECT] PowerShell keys: 1 QR, 2 phone use, 3 no phone, 0 stop clip. "
          f"Output: {collector.output}", flush=True)
    # Scope the camera adapter to this launcher. PBL4 still owns the only camera connection.
    realtime.CameraManager = RecordingCamera
    try:
        return pbl4_main.main(pbl4_args)
    finally:
        realtime.CameraManager = original_camera
        collector.close()


if __name__ == "__main__":
    raise SystemExit(main())

