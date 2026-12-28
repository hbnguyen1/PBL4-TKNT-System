"""One loaded best.pt shared by scene detection, eye state and yawn state."""
import cv2
import numpy as np
import torch

from . import config as cfg
from .unified_model import EYE_CLASSES, YAWN_CLASSES, load_unified_checkpoint


def letterbox_bgr(image, size):
    height, width = image.shape[:2]
    ratio = min(size / width, size / height)
    new_width, new_height = max(1, round(width * ratio)), max(1, round(height * ratio))
    resized = cv2.resize(image, (new_width, new_height), interpolation=cv2.INTER_LINEAR)
    pad_x, pad_y = (size - new_width) // 2, (size - new_height) // 2
    canvas = np.full((size, size, 3), 114, dtype=np.uint8)
    canvas[pad_y:pad_y + new_height, pad_x:pad_x + new_width] = resized
    return canvas, ratio, pad_x, pad_y


class UnifiedInference:
    def __init__(self, checkpoint_path=cfg.MODEL_PATH):
        torch.set_num_threads(cfg.TORCH_CPU_THREADS)
        self.device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
        self.model, _ = load_unified_checkpoint(checkpoint_path, device=self.device)
        self.names = self.model.detector_class_names
        print(f"[UNIFIED MODEL] Only checkpoint: {checkpoint_path} on {self.device}")

    def tensor(self, image, size):
        boxed, ratio, pad_x, pad_y = letterbox_bgr(image, size)
        rgb = cv2.cvtColor(boxed, cv2.COLOR_BGR2RGB)
        tensor = torch.from_numpy(np.ascontiguousarray(rgb.transpose(2, 0, 1)))
        return tensor.float().div_(255.0).to(self.device), ratio, pad_x, pad_y

    def predict_scene(self, frame):
        tensor, ratio, pad_x, pad_y = self.tensor(frame, cfg.SCENE_IMAGE_SIZE)
        with torch.inference_mode():
            predictions, logits = self.model.forward_scene(tensor.unsqueeze(0))
            probabilities = torch.softmax(logits, dim=1)[0]
            index = int(probabilities.argmax().item())
        return predictions, (YAWN_CLASSES[index], float(probabilities[index].item())), (ratio, pad_x, pad_y)

    def predict_eyes(self, crops):
        if not crops:
            return []
        batch = torch.stack([self.tensor(crop, cfg.EYE_IMAGE_SIZE)[0] for crop in crops])
        with torch.inference_mode():
            probabilities = torch.softmax(self.model.forward_eye(batch), dim=1).cpu()
        return [(EYE_CLASSES[int(row.argmax().item())], float(row.max().item())) for row in probabilities]
