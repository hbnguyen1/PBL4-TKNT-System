"""Compare local phone detectors on labeled stills or an offline video replay."""

import argparse
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter
from types import SimpleNamespace

import cv2
import numpy as np
import torch
from ultralytics import YOLO

from pbl4 import config as cfg
from pbl4.inference import UnifiedInference
from pbl4.phone import PhoneUseDetector


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
LEGACY_PATH = cfg.BASE_DIR / "models" / "phone_detection" / "best_yolo11n.pt"


def predictions(inference, legacy):
    def predict_unified(frame):
        raw, _, geometry = inference.predict_scene(frame)
        return raw, geometry

    def predict_legacy(frame):
        tensor, ratio, pad_x, pad_y = inference.tensor(frame, cfg.SCENE_IMAGE_SIZE)
        return legacy(tensor.unsqueeze(0)), (ratio, pad_x, pad_y)

    return [
        ("Unified best.pt", predict_unified, inference.names),
        ("Legacy best_yolo11n.pt", predict_legacy, legacy.names),
    ]


def make_detector(names, sample_every):
    if "phone" not in names.values():
        raise ValueError("Checkpoint has no phone class")
    return PhoneUseDetector(
        SimpleNamespace(names=names),
        conf=cfg.PHONE_CONFIDENCE,
        infer_every=sample_every,
        required_hits=cfg.PHONE_REQUIRED_HITS,
    )


def phone_boxes(detector):
    return [box[:5] for box in detector.cached_boxes if box[5] == "phone"]


def synchronize(device):
    if device.type == "cuda":
        torch.cuda.synchronize(device)


def run_frame(frame, predict, detector, device, timestamp=0.0, qr_visible=False):
    synchronize(device)
    started = perf_counter()
    raw, geometry = predict(frame)
    confirmed = detector.update(frame, raw, geometry, timestamp, driver_qr_visible=qr_visible)
    synchronize(device)
    return confirmed, (perf_counter() - started) * 1000


def report_timing(durations):
    if not durations:
        return
    p90 = quantiles(durations, n=10, method="inclusive")[8] if len(durations) > 1 else durations[0]
    frames_per_second = len(durations) * 1000 / sum(durations)
    print(f"  preprocess + forward + filter: {median(durations):.1f} ms median, "
          f"{p90:.1f} ms p90, {frames_per_second:.1f} FPS")


def read_image(path):
    frame = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError(f"Cannot decode image: {path}")
    return frame


def read_phone_labels(path, width, height, phone_class):
    boxes = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        class_id, cx, cy, bw, bh = line.split()
        if int(class_id) == phone_class:
            cx, cy, bw, bh = float(cx), float(cy), float(bw), float(bh)
            boxes.append(((cx - bw / 2) * width, (cy - bh / 2) * height,
                          (cx + bw / 2) * width, (cy + bh / 2) * height))
    return boxes


def box_iou(a, b):
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - intersection
    return intersection / union if union > 0 else 0.0


def matched_boxes(predicted, targets):
    available = list(targets)
    hits = 0
    for detection in sorted(predicted, key=lambda box: box[4], reverse=True):
        if not available:
            break
        best_iou, index = max((box_iou(detection, target), i) for i, target in enumerate(available))
        if best_iou >= 0.5:
            hits += 1
            available.pop(index)
    return hits


def measure_images(images, label_dir, phone_class, predict, names, device):
    detector = make_detector(names, sample_every=1)
    warmup = read_image(images[0])
    for _ in range(5):
        run_frame(warmup, predict, detector, device)
    durations = []
    tp = fp = fn = positive_frames = false_alarm_frames = missed_frames = 0
    for path in images:
        frame = read_image(path)
        height, width = frame.shape[:2]
        targets = read_phone_labels(label_dir / f"{path.stem}.txt", width, height, phone_class)
        _, duration = run_frame(frame, predict, detector, device)
        detected = phone_boxes(detector)
        hits = matched_boxes(detected, targets)
        tp += hits
        fp += len(detected) - hits
        fn += len(targets) - hits
        positive_frames += bool(targets)
        false_alarm_frames += bool(detected) and not targets
        missed_frames += bool(targets) and hits == 0
        durations.append(duration)

    precision = f"{tp / (tp + fp):.1%}" if tp + fp else "n/a"
    recall = f"{tp / (tp + fn):.1%}" if tp + fn else "n/a"
    print(f"  phone boxes at IoU >= 0.50: TP={tp}, FP={fp}, FN={fn}, "
          f"precision={precision}, recall={recall}")
    print(f"  missed phone images: {missed_frames}/{positive_frames}; "
          f"false alarms on phone-free images: {false_alarm_frames}/{len(images) - positive_frames}")
    report_timing(durations)


def measure_video(path, qr_until, trace, predict, names, device):
    capture = cv2.VideoCapture(str(path))
    try:
        fps = capture.get(cv2.CAP_PROP_FPS)
        if not capture.isOpened() or not np.isfinite(fps) or fps <= 0:
            raise ValueError(f"Cannot read video or determine its frame rate: {path}")
        ok, frame = capture.read()
        if not ok:
            raise ValueError(f"Video has no frames: {path}")
        detector = make_detector(names, sample_every=cfg.PHONE_INFER_EVERY)
        for _ in range(5):
            run_frame(frame, predict, detector, device)
        detector.clear_history(wait_for_qr_phone=qr_until is not None)

        durations, episodes = [], []
        frame_index = box_samples = sampled = 0
        armed_at = None if qr_until is not None else 0.0
        event_saved = False
        while ok:
            timestamp = frame_index / fps
            qr_visible = qr_until is not None and timestamp < qr_until
            if (detector.last_phone_seen_at is not None and
                    timestamp - detector.last_phone_seen_at >= cfg.PHONE_REARM_SECONDS):
                event_saved = False
            confirmed, duration = run_frame(frame, predict, detector, device, timestamp, qr_visible)
            durations.append(duration)
            if detector.waiting_for_qr_phone:
                event_saved = False
            elif armed_at is None:
                armed_at = timestamp
            new_event = confirmed and not event_saved
            if new_event:
                episodes.append(timestamp)
                event_saved = True
            if frame_index % detector.infer_every == 0:
                detected = phone_boxes(detector)
                sampled += 1
                box_samples += bool(detected)
                if trace:
                    confidence = max((box[4] for box in detected), default=0.0)
                    print(f"  {timestamp:7.3f}s box={confidence:.3f} hits={detector.phone_hits} "
                          f"qr_visible={qr_visible} qr_wait={detector.waiting_for_qr_phone} "
                          f"new_event={new_event}")
            frame_index += 1
            ok, frame = capture.read()
    finally:
        capture.release()

    ready = f"{armed_at:.2f}s" if armed_at is not None else "never"
    print(f"  video: {frame_index} frames at {fps:.2f} FPS; phone box samples: {box_samples}/{sampled}")
    print(f"  QR/phone gate opened: {ready}")
    print(f"  simulated events: {len(episodes)} ({', '.join(f'{t:.2f}s' for t in episodes) or 'none'})")
    report_timing(durations)


@torch.inference_mode()
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--dataset", type=Path, help="YOLO split directory containing images/ and labels/")
    source.add_argument("--video", type=Path, help="Local video with constant frame rate")
    parser.add_argument("--phone-class", type=int, default=6, help="Phone class ID in YOLO label files")
    parser.add_argument("--qr-until", type=float, help="Seconds from video start during which the driver QR is visible")
    parser.add_argument("--trace", action="store_true", help="Print the phone state for each sampled video frame")
    args = parser.parse_args()
    if args.video is None and (args.qr_until is not None or args.trace):
        parser.error("--qr-until and --trace require --video")
    if args.qr_until is not None and (not np.isfinite(args.qr_until) or args.qr_until < 0):
        parser.error("--qr-until must be a finite nonnegative number")

    if args.dataset is not None:
        images = sorted(p for p in (args.dataset / "images").glob("*") if p.suffix.lower() in IMAGE_SUFFIXES)
        label_dir = args.dataset / "labels"
        if not images:
            parser.error("dataset must contain images/")
        missing = next((image for image in images if not (label_dir / f"{image.stem}.txt").is_file()), None)
        if missing is not None:
            parser.error(f"missing label file for {missing.name}")
        print(f"YOLO split: {len(images)} images; phone class {args.phone_class}")
    elif not args.video.is_file():
        parser.error("video must be a local file")

    inference = UnifiedInference()
    legacy = YOLO(str(LEGACY_PATH)).model.to(inference.device).eval()
    threshold = make_detector(inference.names, sample_every=1).conf
    print(f"Device: {inference.device}; FP32; input {cfg.SCENE_IMAGE_SIZE}; phone score > {threshold}")
    for name, predict, names in predictions(inference, legacy):
        print(f"\n{name}", flush=True)
        if args.dataset is not None:
            measure_images(images, label_dir, args.phone_class, predict, names, inference.device)
        else:
            measure_video(args.video, args.qr_until, args.trace, predict, names, inference.device)


if __name__ == "__main__":
    main()

