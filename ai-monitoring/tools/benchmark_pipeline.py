"""Offline throughput measurement; never opens a camera or a window."""
import time
import statistics
import cv2
import torch
from pbl4 import config as cfg
from pbl4.inference import UnifiedInference
from pbl4.pipeline import FacePipeline


def main():
    default_threads = torch.get_num_threads()
    engine = UnifiedInference()
    pipeline = FacePipeline(cfg.PROCESS_WIDTH, engine)
    frame = cv2.imread(str(cfg.BASE_DIR / 'assets/debug/debug_webcam_frame.jpg'))
    if frame is None:
        raise RuntimeError('Benchmark image missing')
    try:
        for threads in dict.fromkeys([default_threads, cfg.TORCH_CPU_THREADS]):
            torch.set_num_threads(threads)
            durations = []
            for index in range(8):
                started = time.perf_counter()
                _, yawn, _ = engine.predict_scene(frame)
                pipeline.process(frame.copy(), time.monotonic(), yawn)
                if index > 1:
                    durations.append(time.perf_counter() - started)
            print(f'Threads={threads}: median={statistics.median(durations)*1000:.1f}ms '
                  f'AI FPS={1/statistics.mean(durations):.1f}', flush=True)
    finally:
        pipeline.close()


if __name__ == '__main__':
    main()
