"""Faithful webcam smoke test for aliheibatian/yolo-mobile-use-detection.

The repository's original predict.py uses Ultralytics YOLO, its custom best.pt,
conf=0.6, and default inference size 640. This script keeps that confidence and
image size, changes only the hard-coded model/camera paths and chooses CPU when
CUDA is unavailable. For responsiveness, it runs inference every few frames.

Keys:
  S: save current raw and annotated frames
  Q or Esc: quit
"""
from __future__ import annotations

import csv
import os
import time
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen

import cv2
import torch
import ultralytics
from ultralytics import YOLO


BASE_DIR = Path(__file__).resolve().parent.parent
MODEL_DIR = BASE_DIR / "models"
MODEL_PATH = MODEL_DIR / "aliheibatian_best.pt"
MODEL_URL = "https://raw.githubusercontent.com/aliheibatian/yolo-mobile-use-detection/main/best.pt"
MIN_MODEL_BYTES = 10_000_000  # Repository's best.pt is listed at about 49.6 MB.

CAMERA_INDEX = 0
CAMERA_WIDTH = 640
CAMERA_HEIGHT = 480
IMAGE_SIZE = 640              # Match Ultralytics' default used by the original script.
CONF_THRESHOLD = 0.60         # Same confidence threshold as the author's predict.py.
IOU_THRESHOLD = 0.70
INFERENCE_EVERY_N_FRAMES = 3  # Change to 1 for inference on every frame (slower on CPU).
CPU_THREADS = min(4, os.cpu_count() or 4)
SAVE_DIR = BASE_DIR / "phone_use_test_frames"
CSV_PATH = BASE_DIR / "phone_use_test_log.csv"


def download_model() -> Path:
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    if MODEL_PATH.exists() and MODEL_PATH.stat().st_size >= MIN_MODEL_BYTES:
        print(f"Using existing weights: {MODEL_PATH} ({MODEL_PATH.stat().st_size / 1_000_000:.1f} MB)")
        return MODEL_PATH

    partial = MODEL_PATH.with_suffix(MODEL_PATH.suffix + ".part")
    print("Downloading repository weights (about 50 MB):")
    print(MODEL_URL)
    try:
        request = Request(MODEL_URL, headers={"User-Agent": "Mozilla/5.0"})
        downloaded = 0
        with urlopen(request, timeout=120) as response, partial.open("wb") as output:
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                output.write(block)
                downloaded += len(block)
                print(f"\rDownloaded {downloaded / 1_000_000:.1f} MB", end="", flush=True)
        print()
        if not partial.exists() or partial.stat().st_size < MIN_MODEL_BYTES:
            raise RuntimeError("Downloaded file is too small; it may be an LFS pointer or an error page.")
        partial.replace(MODEL_PATH)
        print(f"Weights saved: {MODEL_PATH}")
        return MODEL_PATH
    except Exception as exc:
        if partial.exists():
            partial.unlink()
        raise RuntimeError(
            "Could not download best.pt. Download the file from the repository and save it as "
            f"{MODEL_PATH}."
        ) from exc


def open_webcam() -> cv2.VideoCapture:
    backends = []
    if hasattr(cv2, "CAP_DSHOW"):
        backends.append(cv2.CAP_DSHOW)
    if hasattr(cv2, "CAP_MSMF"):
        backends.append(cv2.CAP_MSMF)
    backends.append(cv2.CAP_ANY)

    for backend in backends:
        cap = cv2.VideoCapture(CAMERA_INDEX, backend)
        if not cap.isOpened():
            cap.release()
            continue
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAMERA_WIDTH)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAMERA_HEIGHT)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        for _ in range(5):
            ok, frame = cap.read()
            if ok and frame is not None and frame.size:
                return cap
        cap.release()
    raise RuntimeError(
        f"Cannot open webcam index {CAMERA_INDEX}. Close other camera apps or change CAMERA_INDEX to 1."
    )


def draw_label(frame, text: str, org: tuple[int, int], color: tuple[int, int, int]) -> None:
    cv2.putText(frame, text, org, cv2.FONT_HERSHEY_SIMPLEX, 0.58, color, 2, cv2.LINE_AA)


def main() -> None:
    cv2.setNumThreads(1)
    torch.set_num_threads(CPU_THREADS)
    try:
        torch.set_num_interop_threads(1)
    except RuntimeError:
        pass

    model_path = download_model()
    print("Loading model from the repository weights...")
    model = YOLO(str(model_path))

    if isinstance(model.names, dict):
        class_names = {int(index): str(name).strip().lower().replace(" ", "_")
                       for index, name in model.names.items()}
    else:
        class_names = {index: str(name).strip().lower().replace(" ", "_")
                       for index, name in enumerate(model.names)}
    target_ids = [index for index, name in class_names.items() if name == "mobile_used"]
    print(f"Python/PyTorch/Ultralytics: running PyTorch {torch.__version__}, Ultralytics {ultralytics.__version__}")
    print(f"Class names from best.pt: {class_names}")
    if not target_ids:
        raise RuntimeError(
            "Expected class 'mobile_used' was not found in the downloaded checkpoint. "
            f"Actual classes: {class_names}. Do not continue with an unexpected weight file."
        )

    use_cuda = torch.cuda.is_available()
    device = 0 if use_cuda else "cpu"
    print(f"Device selected: {'CUDA GPU' if use_cuda else 'CPU'}")
    if use_cuda:
        print(f"GPU: {torch.cuda.get_device_name(0)}")
    print(f"Inference config: imgsz={IMAGE_SIZE}, conf={CONF_THRESHOLD}, iou={IOU_THRESHOLD}")
    print(f"Inference every {INFERENCE_EVERY_N_FRAMES} frames. Set it to 1 in the script for every frame.")
    print("Test one action at a time: phone in hand, phone at ear, scratching ear without phone, mouse at ear.")
    print("Keys: S = save raw/annotated frames; Q or Esc = quit.")

    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    cap = open_webcam()
    frame_index = 0
    frame_counter = 0
    fps_counter_start = time.perf_counter()
    camera_fps = 0.0
    infer_fps = 0.0
    last_inference_end: float | None = None
    inference_ms = 0.0
    detections: list[tuple[float, int, int, int, int]] = []
    csv_file = CSV_PATH.open("w", newline="", encoding="utf-8-sig")
    writer = csv.writer(csv_file)
    writer.writerow([
        "timestamp", "frame", "num_detections", "max_confidence", "inference_ms",
        "inference_rate_per_sec", "camera_fps", "device", "imgsz", "conf_threshold"
    ])

    try:
        while True:
            ok, frame = cap.read()
            if not ok or frame is None:
                print("Could not read a webcam frame.")
                break
            frame_index += 1
            frame_counter += 1
            raw_frame = frame.copy()

            if frame_index == 1 or frame_index % INFERENCE_EVERY_N_FRAMES == 0:
                started = time.perf_counter()
                results = model.predict(
                    source=frame,
                    imgsz=IMAGE_SIZE,
                    conf=CONF_THRESHOLD,
                    iou=IOU_THRESHOLD,
                    classes=target_ids,
                    device=device,
                    max_det=10,
                    verbose=False,
                )
                ended = time.perf_counter()
                inference_ms = (ended - started) * 1000.0
                if last_inference_end is not None and ended > last_inference_end:
                    infer_fps = 1.0 / (ended - last_inference_end)
                last_inference_end = ended

                detections = []
                for result in results:
                    if result.boxes is None:
                        continue
                    for box in result.boxes:
                        score = float(box.conf[0].item())
                        x1, y1, x2, y2 = map(int, box.xyxy[0].tolist())
                        detections.append((score, x1, y1, x2, y2))

                max_conf = max((item[0] for item in detections), default=0.0)
                writer.writerow([
                    datetime.now().isoformat(timespec="seconds"), frame_index,
                    len(detections), f"{max_conf:.4f}", f"{inference_ms:.2f}",
                    f"{infer_fps:.3f}", f"{camera_fps:.2f}",
                    "cuda" if use_cuda else "cpu", IMAGE_SIZE, CONF_THRESHOLD,
                ])
                csv_file.flush()

            for score, x1, y1, x2, y2 in detections:
                cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 0, 255), 2)
                draw_label(frame, f"mobile_used {score:.2f}", (x1, max(22, y1 - 7)), (0, 0, 255))

            if detections:
                max_conf = max(item[0] for item in detections)
                draw_label(frame, f"MOBILE_USED DETECTED | max={max_conf:.2f}", (10, 28), (0, 0, 255))
            else:
                draw_label(frame, f"NO DETECTION at conf >= {CONF_THRESHOLD:.2f}", (10, 28), (0, 180, 0))

            elapsed = time.perf_counter() - fps_counter_start
            if elapsed >= 1.0:
                camera_fps = frame_counter / elapsed
                frame_counter = 0
                fps_counter_start = time.perf_counter()
            draw_label(frame, f"Inference: {inference_ms:.0f} ms | rate: {infer_fps:.2f}/s", (10, 56), (255, 255, 255))
            draw_label(frame, f"Camera: {camera_fps:.1f} FPS | device: {'GPU' if use_cuda else 'CPU'}", (10, 82), (255, 255, 255))
            draw_label(frame, "S: save   Q/Esc: quit", (10, 108), (255, 255, 255))

            cv2.imshow("aliheibatian YOLO11m - original threshold test", frame)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), ord("Q"), 27):
                break
            if key in (ord("s"), ord("S")):
                tag = datetime.now().strftime("%Y%m%d_%H%M%S")
                raw_path = SAVE_DIR / f"{tag}_raw.jpg"
                annotated_path = SAVE_DIR / f"{tag}_annotated.jpg"
                cv2.imwrite(str(raw_path), raw_frame)
                cv2.imwrite(str(annotated_path), frame)
                print(f"Saved raw image: {raw_path}")
                print(f"Saved annotated image: {annotated_path}")
    finally:
        cap.release()
        cv2.destroyAllWindows()
        csv_file.close()
        print(f"CSV log: {CSV_PATH}")
        print(f"Saved frames: {SAVE_DIR}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nERROR: {exc}")
        print("If weights downloaded correctly but loading fails, send the full traceback and version lines.")
        raise
