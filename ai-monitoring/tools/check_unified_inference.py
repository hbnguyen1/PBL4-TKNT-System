"""Real-model smoke test without a camera/window; run from the project root.

python -m tools.check_unified_inference [--compare-legacy]
The optional comparison uses archived architecture loading only as a test oracle.
The production loader is guarded against reading any checkpoint except the configured model.
"""
import argparse
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import torch

from pbl4 import config as cfg
from pbl4.inference import UnifiedInference
from pbl4.phone import PhoneUseDetector
from pbl4.pipeline import FacePipeline


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--compare-legacy", action="store_true")
    args = parser.parse_args()
    torch.set_num_threads(2)
    baseline = None
    if args.compare_legacy:
        from legacy.unified_multitask_model import load_unified_checkpoint

        baseline, _ = load_unified_checkpoint(
            cfg.MODEL_PATH, cfg.BASE_DIR / "models/phone_detection/best_yolo11n.pt", "cpu"
        )

    loads = []
    original_load = torch.load

    def only_best(path, *args, **kwargs):
        resolved = Path(path).resolve()
        if resolved != cfg.MODEL_PATH.resolve():
            raise AssertionError(f"Unexpected checkpoint dependency: {resolved}")
        loads.append(resolved)
        return original_load(path, *args, **kwargs)

    with patch.object(torch, "load", side_effect=only_best), \
         patch.object(torch.hub, "download_url_to_file", side_effect=AssertionError("Unexpected download")):
        engine = UnifiedInference()
        if baseline is not None:
            new_state = engine.model.state_dict()
            for name, tensor in baseline.state_dict().items():
                assert torch.equal(tensor.cpu(), new_state[name].cpu()), name
            torch.manual_seed(42)
            scene = torch.rand(1, 3, cfg.SCENE_IMAGE_SIZE, cfg.SCENE_IMAGE_SIZE)
            eyes = torch.rand(2, 3, cfg.EYE_IMAGE_SIZE, cfg.EYE_IMAGE_SIZE)
            with torch.inference_mode():
                old_det, old_yawn = baseline.forward_scene(scene)
                new_det, new_yawn = engine.model.forward_scene(scene.to(engine.device))
                old_det = old_det[0] if isinstance(old_det, tuple) else old_det
                new_det = new_det[0] if isinstance(new_det, tuple) else new_det
                torch.testing.assert_close(old_det, new_det.cpu(), rtol=1e-4, atol=1e-5)
                torch.testing.assert_close(old_yawn, new_yawn.cpu(), rtol=1e-4, atol=1e-5)
                torch.testing.assert_close(
                    baseline.forward_eye(eyes), engine.model.forward_eye(eyes.to(engine.device)).cpu(),
                    rtol=1e-4, atol=1e-5,
                )
            print("PASS: all trained tensors and three branch outputs match the old loader.")

        frame = cv2.imread(str(cfg.BASE_DIR / "assets/debug/debug_webcam_frame.jpg"))
        if frame is None:
            frame = np.zeros((480, 640, 3), dtype=np.uint8)
        predictions, yawn, geometry = engine.predict_scene(frame)
        eye_image = cv2.imread(str(cfg.BASE_DIR / "assets/debug/debug_mp_left_eye.jpg"))
        if eye_image is None:
            eye_image = np.zeros((64, 64, 3), dtype=np.uint8)
        eye_results = engine.predict_eyes([eye_image, eye_image])
        assert len(eye_results) == 2
        assert all(label in ("Open", "Closed") and 0 <= conf <= 1 for label, conf in eye_results)
        assert yawn[0] in ("yawn", "no_yawn") and 0 <= yawn[1] <= 1
        detector = PhoneUseDetector(engine)
        detector.update(frame, predictions, geometry)
        detector.draw(frame.copy())
        pipeline = FacePipeline(cfg.PROCESS_WIDTH, engine)
        try:
            assert pipeline.eyes.inference is engine
            result, state, _ = pipeline.process(frame.copy(), 1.0, yawn)
            print(f"PASS: scene, eye batch, behavior/QR and FaceMesh pipeline; face={result.face_detected}, state={state}")
        finally:
            pipeline.close()
        assert loads == [cfg.MODEL_PATH.resolve()], loads
        print(f"PASS: production path opened exactly one checkpoint: {cfg.MODEL_PATH.relative_to(cfg.BASE_DIR)}")


if __name__ == "__main__":
    main()
