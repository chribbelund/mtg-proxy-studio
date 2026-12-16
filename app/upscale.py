"""AI upscaling with Real-ESRGAN (realesr-general-x4v3) on CPU via ONNX Runtime.

Images are processed in overlapping tiles so memory stays bounded.
"""
import os
import threading

import numpy as np
from PIL import Image

from .config import MODEL_PATH, UPSCALE_THREADS

SCALE = 4
TILE = 256
PAD = 12

_session = None
_lock = threading.Lock()


def available() -> bool:
    return MODEL_PATH.exists()


def _get_session():
    global _session
    if _session is None:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        threads = UPSCALE_THREADS or os.cpu_count() or 4
        opts.intra_op_num_threads = threads
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        _session = ort.InferenceSession(str(MODEL_PATH), opts, providers=["CPUExecutionProvider"])
    return _session


def upscale_x4(img: Image.Image, progress=None) -> Image.Image:
    """Return the image upscaled 4x. `progress(fraction)` is called per tile."""
    sess = _get_session()
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    h, w, _ = rgb.shape
    out = np.zeros((h * SCALE, w * SCALE, 3), dtype=np.float32)
    tiles_y = range(0, h, TILE)
    tiles_x = range(0, w, TILE)
    total = len(tiles_y) * len(tiles_x)
    done = 0
    with _lock:  # one inference at a time; it already uses every core
        for y in tiles_y:
            for x in tiles_x:
                y0, y1 = max(y - PAD, 0), min(y + TILE + PAD, h)
                x0, x1 = max(x - PAD, 0), min(x + TILE + PAD, w)
                patch = rgb[y0:y1, x0:x1].transpose(2, 0, 1)[None]
                res = sess.run(None, {"input": patch})[0][0].transpose(1, 2, 0)
                ty, tx = (y - y0) * SCALE, (x - x0) * SCALE
                th, tw = (min(y + TILE, h) - y) * SCALE, (min(x + TILE, w) - x) * SCALE
                out[y * SCALE:y * SCALE + th, x * SCALE:x * SCALE + tw] = res[ty:ty + th, tx:tx + tw]
                done += 1
                if progress:
                    progress(done / total)
    return Image.fromarray((np.clip(out, 0, 1) * 255).round().astype(np.uint8))
