"""PDF generation jobs: fetch art, normalise, AI-upscale, then run create_pdf.py."""
import asyncio
import hashlib
import io
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path

from PIL import Image, ImageOps

from . import sources, store, upscale
from .config import PREPARED_CACHE, SCM_DIR, SOURCE_CACHE
from .templates import card_size_inches, get_template, pdf_args

Image.MAX_IMAGE_PIXELS = None

MTG_BACK_URL = "https://backs.scryfall.io/png/0/a/0aeebaf5-8c7d-4636-9e82-8c27447861f7.png"
MPC_BLEED_IN = (2.72, 3.70)  # typical MPCFill image size including bleed
CARD_IN = (2.5, 3.5)

jobs: dict[str, dict] = {}
_queue: asyncio.Queue | None = None


def queue() -> asyncio.Queue:
    global _queue
    if _queue is None:
        _queue = asyncio.Queue()
    return _queue


def submit(project_id: str) -> dict:
    job = {"id": uuid.uuid4().hex[:12], "project_id": project_id, "status": "queued", "progress": 0.0,
           "message": "Waiting in queue", "log": [], "pdf": None, "error": None, "created": time.time()}
    jobs[job["id"]] = job
    queue().put_nowait(job["id"])
    return job


async def worker() -> None:
    while True:
        job_id = await queue().get()
        job = jobs[job_id]
        try:
            job["status"] = "running"
            await _run(job)
            job["status"] = "done"
            job["progress"] = 1.0
            job["message"] = "PDF ready"
        except Exception as e:  # report every failure to the UI
            job["status"] = "error"
            job["error"] = str(e) or e.__class__.__name__
            job["message"] = "Generation failed"
            job["log"].append(traceback.format_exc())
        finally:
            queue().task_done()


def _log(job: dict, msg: str) -> None:
    job["message"] = msg
    job["log"].append(msg)


async def _run(job: dict) -> None:
    project = store.load(job["project_id"])
    settings = project["settings"]
    template = get_template(settings["template"])
    if template is None:
        raise ValueError(f"Unknown template {settings['template']}")
    if not project["cards"]:
        raise ValueError("The project has no cards. Add cards before generating a PDF.")

    card_in = card_size_inches(template) if template["kind"] != "specialty" else CARD_IN
    ppi = int(settings["ppi"])
    target = (round(card_in[0] * ppi), round(card_in[1] * ppi))
    do_upscale = bool(settings.get("upscale")) and upscale.available()

    work = Path(tempfile.mkdtemp(prefix="job-"))
    front, ds, back = work / "front", work / "double_sided", work / "back"
    for d in (front, ds, back):
        d.mkdir()

    faces = [(ci, fi, card) for ci, card in enumerate(project["cards"]) for fi in range(len(card["faces"]))
             if card["faces"][fi]]
    total = max(len(faces), 1)
    prepared: dict[tuple[int, int], Path] = {}
    try:
        for n, (ci, fi, card) in enumerate(faces):
            art = card["faces"][fi]
            label = card["face_names"][fi] if fi < len(card["face_names"]) else card["name"]
            base = n / total * 0.85

            def prog(frac, base=base):
                job["progress"] = base + frac / total * 0.85

            _log(job, f"Preparing {label} ({n + 1}/{len(faces)})")
            prepared[(ci, fi)] = await _prepare(art, target, do_upscale, prog, job, label)

        # Lay the files out the way create_pdf.py expects: one file per copy, DFC backs
        # under the same name in double_sided/.
        for ci, card in enumerate(project["cards"]):
            if (ci, 0) not in prepared:
                _log(job, f"Skipped {card['name']}: no art selected")
                continue
            slug = re.sub(r"[^a-z0-9]+", "-", card["name"].lower()).strip("-")[:40]
            for copy in range(int(card.get("qty", 1))):
                fname = f"{ci:03d}-{copy:02d}-{slug}.jpg"
                _place(prepared[(ci, 0)], front / fname)
                if (ci, 1) in prepared:
                    _place(prepared[(ci, 1)], ds / fname)

        only_fronts = settings.get("back") == "none"
        if not only_fronts:
            back_src = store.project_dir(project["id"]) / "custom_back.png"
            if settings.get("back") == "custom" and back_src.exists():
                img = Image.open(back_src)
                _finish(img, target).save(back / "back.jpg", quality=95)
            else:
                _log(job, "Preparing card back")
                art = {"id": "sf:mtg-back", "source": "official", "faces": [{"url": MTG_BACK_URL}]}
                _place(await _prepare(art, target, do_upscale, None, job, "card back"), back / "back.jpg")

        out_dir = store.project_dir(project["id"]) / "pdfs"
        out_dir.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_name = f"{stamp}-{template['id']}.pdf"
        out_path = out_dir / out_name

        args = [sys.executable, "create_pdf.py",
                "--front_dir_path", str(front), "--back_dir_path", str(back),
                "--double_sided_dir_path", str(ds), "--output_path", str(out_path),
                *pdf_args(template),
                "--registration", str(settings.get("registration", "4")),
                "--ppi", str(ppi), "--quality", str(int(settings.get("quality", 100)))]
        if only_fronts:
            args.append("--only_fronts")
        if settings.get("extend_corners"):
            args += ["--extend_corners", settings["extend_corners"]]
        if settings.get("label"):
            args += ["--label", settings["label"]]

        _log(job, "Laying out pages with silhouette-card-maker")
        job["progress"] = 0.9
        job["log"].append(" ".join(a if " " not in a else f'"{a}"' for a in args[1:]))
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(SCM_DIR), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "MPLBACKEND": "Agg"})
        out, _ = await proc.communicate()
        text = out.decode(errors="replace").strip()
        if text:
            job["log"].append(text[-4000:])
        if proc.returncode != 0 or not out_path.exists():
            raise RuntimeError(f"create_pdf.py exited with code {proc.returncode}: {text[-400:]}")

        record = {"file": out_name, "created": time.time(), "template": template["id"],
                  "registration": settings.get("registration"), "ppi": ppi,
                  "cards": sum(int(c.get("qty", 1)) for c in project["cards"]),
                  "size": out_path.stat().st_size, "upscaled": do_upscale}
        project = store.load(project["id"])  # may have been edited meanwhile
        project.setdefault("pdfs", []).append(record)
        store.save(project)
        job["pdf"] = record
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _place(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy(src, dst)


async def _source_bytes(art: dict, face: dict) -> bytes:
    key = hashlib.sha256((art["id"] + "|" + (face.get("url") or face.get("identifier") or "")).encode()).hexdigest()
    path = SOURCE_CACHE / key
    if path.exists():
        return path.read_bytes()
    if face.get("identifier"):
        data = await sources.download_mpcfill(face["identifier"])
    else:
        data = await sources.download(face["url"])
    path.write_bytes(data)
    return data


async def _prepare(art: dict, target: tuple[int, int], do_upscale: bool, prog, job: dict, label: str) -> Path:
    face = art["faces"][0]
    key = hashlib.sha256(f"{art['id']}|{face.get('url') or face.get('identifier')}|{target}|{do_upscale}|v2"
                         .encode()).hexdigest()
    out = PREPARED_CACHE / f"{key}.jpg"
    if out.exists():
        return out
    data = await _source_bytes(art, face)
    img = await asyncio.to_thread(_open_normalised, data, art.get("source") == "community")
    if do_upscale and img.width < target[0] * 0.92:
        factor = target[0] / img.width
        _log(job, f"AI upscaling {label} ({img.width} px → {target[0]} px wide, {factor:.1f}x)")
        img = await asyncio.to_thread(upscale.upscale_x4, img, prog)
    final = await asyncio.to_thread(_finish, img, target)
    await asyncio.to_thread(final.save, out, "JPEG", quality=95, subsampling=0)
    return out


def _open_normalised(data: bytes, has_bleed: bool) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = _flatten_corners(img.convert("RGBA"))
    img = img.convert("RGB")
    if has_bleed:
        img = _crop_bleed(img)
    return img


def _crop_bleed(img: Image.Image) -> Image.Image:
    """MPCFill art includes ~1/8" bleed; crop to the 2.5 x 3.5 in card."""
    w, h = img.size
    ratio = w / h
    if ratio < 0.70 or ratio > 0.76:  # not a bleed-sized image; leave it alone
        return img
    cw = round(w * CARD_IN[0] / MPC_BLEED_IN[0])
    ch = round(h * CARD_IN[1] / MPC_BLEED_IN[1])
    left, top = (w - cw) // 2, (h - ch) // 2
    return img.crop((left, top, left + cw, top + ch))


def _flatten_corners(img: Image.Image) -> Image.Image:
    """Fill Scryfall's transparent rounded corners with the card's border colour."""
    w, h = img.size
    samples = [img.getpixel((x, y)) for x, y in
               ((w // 2, 3), (w // 2, h - 4), (3, h // 2), (w - 4, h // 2))]
    opaque = [s for s in samples if s[3] > 200] or [(0, 0, 0, 255)]
    color = tuple(sorted(c[i] for c in opaque)[len(opaque) // 2] for i in range(3))
    bg = Image.new("RGBA", img.size, color + (255,))
    bg.alpha_composite(img)
    return bg


def _finish(img: Image.Image, target: tuple[int, int]) -> Image.Image:
    img = img.convert("RGB")
    if img.size == target:
        return img
    return ImageOps.fit(img, target, method=Image.Resampling.LANCZOS)
