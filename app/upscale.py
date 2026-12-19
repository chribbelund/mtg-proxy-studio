"""AI upscaling with Real-ESRGAN (realesr-general-x4v3) on the CPU via OpenVINO.

Images are processed in overlapping tiles so memory stays bounded. On CPUs with bfloat16
support the model runs in that precision: about twice as fast, with differences of a few
levels out of 255 before the image is scaled down for printing.
"""
import gc
import threading

import numpy as np
from PIL import Image

from .config import MODEL_PATH, UPSCALE_THREADS

SCALE = 4
TILE = 256
PAD = 12
STREAMS = 2  # tiles in flight; more streams cost memory and gain almost nothing

_queue = None
_lock = threading.Lock()


def available() -> bool:
    return MODEL_PATH.exists()


def _get_queue():
    global _queue
    if _queue is None:
        import openvino as ov
        core = ov.Core()
        config = {"NUM_STREAMS": STREAMS}
        if UPSCALE_THREADS:
            config["INFERENCE_NUM_THREADS"] = UPSCALE_THREADS
        if "BF16" in core.get_property("CPU", "OPTIMIZATION_CAPABILITIES"):
            config["INFERENCE_PRECISION_HINT"] = "bf16"
        model = core.read_model(str(MODEL_PATH))
        side = TILE + 2 * PAD
        model.reshape([1, 3, side, side])  # a fixed tile size lets the runtime plan ahead
        _queue = ov.AsyncInferQueue(core.compile_model(model, "CPU", config), STREAMS)
    return _queue


def upscale_x4(img: Image.Image) -> Image.Image:
    """Return the image upscaled 4x."""
    with _lock:  # one image at a time: it already uses every core, and buffers are large
        return _upscale_x4(img)


def _upscale_x4(img: Image.Image) -> Image.Image:
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    h, w, _ = rgb.shape
    # Pad so every tile has the same size, including those at the edges.
    padded = np.pad(rgb, ((PAD, PAD + -h % TILE), (PAD, PAD + -w % TILE), (0, 0)), mode="edge")
    out = np.empty((h * SCALE, w * SCALE, 3), dtype=np.uint8)
    tiles = [(y, x) for y in range(0, h, TILE) for x in range(0, w, TILE)]
    edge = PAD * SCALE

    def store(request, pos):
        y, x = pos
        th, tw = min(TILE, h - y) * SCALE, min(TILE, w - x) * SCALE
        res = request.get_output_tensor(0).data[0, :, edge:edge + th, edge:edge + tw]
        out[y * SCALE:y * SCALE + th, x * SCALE:x * SCALE + tw] = \
            (np.clip(res, 0, 1) * 255 + 0.5).astype(np.uint8).transpose(1, 2, 0)

    side = TILE + 2 * PAD
    queue = _get_queue()
    queue.set_callback(store)
    for y, x in tiles:
        patch = np.ascontiguousarray(padded[y:y + side, x:x + side].transpose(2, 0, 1)[None])
        queue.start_async({0: patch}, (y, x))
    queue.wait_all()
    return Image.fromarray(out)


def release() -> None:
    """Free the model's memory before memory-hungry PDF layout."""
    global _queue
    with _lock:
        _queue = None
    gc.collect()
    try:  # hand freed heap pages back to the system (glibc keeps them otherwise)
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass
