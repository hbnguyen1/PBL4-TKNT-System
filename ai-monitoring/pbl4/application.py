"""Application lifecycle and frame loop; feature algorithms live in their modules."""
import time
from collections import deque

import cv2

from . import config as cfg
from .camera import CameraManager
from .display import draw_preview
from .pipeline import FacePipeline
from .inference import UnifiedInference


def load_optional_phone_detector(inference):
    if not cfg.PHONE_DETECTION_ENABLED:
        return None
    try:
        from .phone import PhoneUseDetector

        detector = PhoneUseDetector(
            inference,
            conf=cfg.PHONE_CONFIDENCE,
            infer_every=cfg.PHONE_INFER_EVERY,
            required_hits=cfg.PHONE_REQUIRED_HITS,
            mirror_predict=inference.predict_scene if cfg.PHONE_MIRROR_FALLBACK else None,
            bright_predict=inference.predict_scene if cfg.PHONE_BRIGHT_FALLBACK else None,
        )
        print("Phone detector loaded; QR identity runs independently.")
        return detector
    except Exception as exc:
        print(f"Phone detector unavailable; continuing with face monitoring: {exc}")
        return None


def run_synchronous():
    camera = CameraManager()
    pipeline = None
    try:
        inference = UnifiedInference(cfg.MODEL_PATH)
        pipeline = FacePipeline(cfg.PROCESS_WIDTH, inference)
        phone = load_optional_phone_detector(inference)
        if not camera.open():
            return 1

        print("V3 modular pipeline: auto-calibrates when looking straight; C: recalibrate; Q: quit.")
        loop_times = deque(maxlen=20)
        resolution_printed = False
        fps = 0.0
        while True:
            started = time.perf_counter()
            now = time.monotonic()
            capture = camera.read()
            if capture.retry:
                continue
            if capture.frame is None:
                return 1
            frame = capture.frame
            if capture.switched:
                pipeline.reset()
                loop_times.clear()
                resolution_printed = False
                fps = 0.0
                started = time.perf_counter()
                now = time.monotonic()
            if not resolution_printed:
                height, width = frame.shape[:2]
                print(f"Camera resolution: {width}x{height}")
                resolution_printed = True

            # One scene pass supplies detection and yawn logits; the eye batch
            # below uses the same model instance.
            predictions, yawn_prediction, geometry = inference.predict_scene(frame)
            if phone is not None:
                try:
                    phone.update(frame, predictions, geometry)
                except Exception as exc:
                    print(f"Phone detection runtime error; disabling phone module: {exc}")
                    phone = None

            pipeline.set_scene_predictions(predictions)
            result, state, _ = pipeline.process(frame.copy(), now, yawn_prediction)
            elapsed = time.perf_counter() - started
            if elapsed > 0:
                loop_times.append(elapsed)
                fps = len(loop_times) / sum(loop_times)
            draw_preview(frame, fps, result, state=state)
            display_frame = cv2.resize(frame, (800, 600), interpolation=cv2.INTER_LINEAR)
            cv2.imshow("Driver Monitoring System", display_frame)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("c"), ord("C")):
                pipeline.recalibrate()
            elif key in (ord("q"), ord("Q")):
                return 0
    finally:
        camera.close()
        if pipeline is not None:
            pipeline.close()
        cv2.destroyAllWindows()
        print("Driver monitoring stopped.")


def run():
    from .realtime import run_realtime
    return run_realtime()
