"""One shared YOLO11 network with detection, eye-state and yawn-classification heads.

The detector backbone/neck is shared by all three tasks. The complete model is
saved to one checkpoint. Head-turn left/right remains a separate MediaPipe +
solvePnP geometry routine, as requested by the project.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import torch
import torch.nn as nn
import torch.nn.functional as F
from ultralytics.nn.tasks import DetectionModel


EYE_CLASSES = ["Closed", "Open"]
YAWN_CLASSES = ["no_yawn", "yawn"]


class UnifiedYOLO11MultiTask(nn.Module):
    """One YOLO11 model with shared features and two auxiliary classifiers.

    Outputs:
      - object detection from the original YOLO head (7 dataset classes)
      - eye-state classification from eye crops: Closed/Open
      - whole-frame yawn classification: no_yawn/yawn

    The auxiliary classification heads use the same YOLO11 backbone/neck, not
    a separately loaded CNN. Thus the trained checkpoint contains one shared
    feature extractor and all heads together.
    """

    def __init__(self, detector_classes, classifier_hidden: int = 256):
        super().__init__()
        # v1 checkpoints use YOLO11n. Build its architecture from the YAML bundled
        # with Ultralytics; every trained tensor then comes from best.pt only.
        self.detector = DetectionModel("yolo11n.yaml", ch=3, nc=len(detector_classes), verbose=False)
        self.detector.names = dict(enumerate(detector_classes))
        # Preserve the SPPF attributes of this trained v1 checkpoint explicitly;
        # parameterless activations are not represented in a state_dict.
        sppf = self.detector.model[9]
        sppf.cv1.act = nn.Identity()
        sppf.n = 3
        sppf.add = False

        # Ultralytics inference/best checkpoints can contain the EMA copy, whose
        # parameters are deliberately frozen (requires_grad=False) for inference.
        # This project fine-tunes the loaded detector as the shared backbone, so
        # explicitly re-enable gradients after loading the checkpoint.
        for parameter in self.detector.parameters():
            parameter.requires_grad_(True)
        trainable_numel = sum(p.numel() for p in self.detector.parameters() if p.requires_grad)
        if trainable_numel == 0:
            raise RuntimeError(
                "YOLO detector has no trainable parameters after loading; "
                "could not enable gradients on the base weights."
            )

        # Compatibility fix: the installed Ultralytics detection criterion reads
        # model.args.box / .cls / .dfl as attributes, but loaded checkpoints or
        # custom model construction may leave model.args as a plain dict.
        # Preserve existing arguments while normalizing them to attribute access.
        detector_args = getattr(self.detector, "args", None)
        if isinstance(detector_args, dict):
            detector_args = SimpleNamespace(**detector_args)
        elif detector_args is None:
            detector_args = SimpleNamespace()
        for key, default_value in (("box", 7.5), ("cls", 0.5), ("dfl", 1.5)):
            if not hasattr(detector_args, key):
                setattr(detector_args, key, default_value)
        self.detector.args = detector_args
        # Ensure a criterion created earlier with old/dict args is not reused.
        self.detector.criterion = None

        # Infer the combined feature width from the input maps to the YOLO Detect head.
        was_training = self.detector.training
        self.detector.eval()
        try:
            with torch.no_grad():
                dummy = torch.zeros(1, 3, 320, 320)
                _, pooled = self._run_shared_features(dummy, run_detector=True)
                feature_dim = int(pooled.shape[1])
        finally:
            self.detector.train(was_training)

        self.eye_classifier = nn.Sequential(
            nn.Linear(feature_dim, classifier_hidden),
            nn.SiLU(),
            nn.Dropout(p=0.20),
            nn.Linear(classifier_hidden, len(EYE_CLASSES)),
        )
        self.yawn_classifier = nn.Sequential(
            nn.Linear(feature_dim, classifier_hidden),
            nn.SiLU(),
            nn.Dropout(p=0.20),
            nn.Linear(classifier_hidden, len(YAWN_CLASSES)),
        )

        names = getattr(self.detector, "names", None)
        if isinstance(names, dict):
            self.detector_class_names = {int(k): str(v) for k, v in names.items()}
        elif isinstance(names, (list, tuple)):
            self.detector_class_names = {i: str(v) for i, v in enumerate(names)}
        else:
            self.detector_class_names = {}

    def _run_shared_features(self, images: torch.Tensor, run_detector: bool):
        """Run the YOLO graph once and pool the three feature maps before Detect."""
        layers = self.detector.model
        saved_outputs = []
        x = images
        detect_index = len(layers) - 1

        for i, layer in enumerate(layers):
            if layer.f != -1:
                if isinstance(layer.f, int):
                    x = saved_outputs[layer.f]
                else:
                    x = [x if j == -1 else saved_outputs[j] for j in layer.f]

            if i == detect_index:
                # For YOLO11, the Detect input is a list of feature pyramid maps.
                feature_maps = x if isinstance(x, (list, tuple)) else [x]
                pooled = torch.cat(
                    [F.adaptive_avg_pool2d(feat, output_size=1).flatten(1) for feat in feature_maps],
                    dim=1,
                )
                predictions = layer(feature_maps) if run_detector else None
                return predictions, pooled

            x = layer(x)
            saved_outputs.append(x if layer.i in self.detector.save else None)

        raise RuntimeError("YOLO model ended without a Detect head.")

    def forward_scene(self, images: torch.Tensor):
        """Single full-frame forward: detector predictions + yawn/no-yawn logits."""
        det_predictions, pooled = self._run_shared_features(images, run_detector=True)
        yawn_logits = self.yawn_classifier(pooled)
        return det_predictions, yawn_logits

    def forward_eye(self, eye_crops: torch.Tensor) -> torch.Tensor:
        """Classify eye crops with the same shared YOLO feature extractor."""
        _, pooled = self._run_shared_features(eye_crops, run_detector=False)
        return self.eye_classifier(pooled)

    def forward_yawn(self, full_frames: torch.Tensor) -> torch.Tensor:
        """Classify full-frame images as no_yawn/yawn with shared features."""
        _, pooled = self._run_shared_features(full_frames, run_detector=False)
        return self.yawn_classifier(pooled)


def load_unified_checkpoint(
    checkpoint_path: str | Path,
    device: str | torch.device = "cpu",
) -> tuple[UnifiedYOLO11MultiTask, dict]:
    """Recreate the architecture and load the one-checkpoint unified model."""
    checkpoint = torch.load(str(checkpoint_path), map_location="cpu", weights_only=True)
    if checkpoint.get("format") != "UnifiedYOLO11MultiTask-v1":
        raise ValueError("Expected the trained UnifiedYOLO11MultiTask-v1 best.pt checkpoint.")
    classes = checkpoint.get("detector_classes")
    if not isinstance(classes, list) or not classes:
        raise ValueError("Checkpoint is missing detector_classes.")
    if checkpoint.get("eye_classes") != EYE_CLASSES or checkpoint.get("yawn_classes") != YAWN_CLASSES:
        raise ValueError("Checkpoint eye/yawn class order is incompatible.")
    state = checkpoint.get("model_state")
    if state is None:
        raise KeyError("Checkpoint does not contain 'model_state'.")
    hidden = int(state["eye_classifier.0.weight"].shape[0])
    model = UnifiedYOLO11MultiTask(classes, classifier_hidden=hidden)
    model.load_state_dict(state, strict=True)
    model.to(device)
    model.eval()
    return model, checkpoint
