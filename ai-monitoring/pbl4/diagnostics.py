"""Read-only environment checks; never open a camera or configure the ESP32."""
import importlib
import sys

from . import config as cfg


def check_environment():
    print("Python:", sys.executable)
    print("Version:", sys.version.split()[0])
    print("Project:", cfg.BASE_DIR)
    print("Camera mode:", cfg.CAMERA_MODE)
    failures = []
    names = ["numpy", "cv2", "torch", "mediapipe", "torchvision", "ultralytics"]
    if cfg.WEB_STREAM_ENABLED:
        names.extend(["fastapi", "uvicorn"])
    for name in names:
        try:
            module = importlib.import_module(name)
            if name == "mediapipe" and not hasattr(module, "solutions"):
                raise RuntimeError("This pipeline requires mediapipe.solutions.face_mesh")
            print(f"OK {name}: {getattr(module, '__version__', 'installed')}")
        except Exception as exc:
            failures.append(name)
            print(f"FAIL {name}: {exc}")
    paths = [cfg.MODEL_PATH]
    for path in paths:
        if path.is_file():
            print("OK model file:", path)
        else:
            failures.append(str(path))
            print("FAIL missing model:", path)
    print("No camera opened. Model contents/inference are not tested by this check.")
    return 1 if failures else 0
