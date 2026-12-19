"""PDF generation jobs: fetch art, normalise, AI-upscale, then run create_pdf.py.

Art is prepared several cards at a time, and also ahead of time: once a project has been
left alone for a few seconds its art is fetched and upscaled in the background, so that
"Generate" usually only has to lay out the pages."""
import asyncio
import hashlib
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
from .config import CACHE_LIMIT_GB, PREPARE_AHEAD, PREPARED_CACHE, SOURCE_CACHE
from .templates import card_size_inches, get_template, pdf_args

APP_ROOT = Path(__file__).resolve().parent.parent
DOWNLOADS = 6   # art files fetched at once
PREPARERS = 3   # images decoded / scaled / saved at once (upscaling itself runs one at a time)


def _available_mb() -> int | None:
    """Memory this container can still use: the cgroup limit if set, else MemAvailable."""
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        used = int(Path("/sys/fs/cgroup/memory.current").read_text().strip())
        if limit != "max":
            return (int(limit) - used) // 2**20
    except (OSError, ValueError):
        pass
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def sheet_cost_mb(ppi: int) -> int:
    """Peak memory of app.scm_runner for A4, whatever the number of sheets (measured)."""
    return int(180 + 520 * (ppi / 600) ** 2)


Image.MAX_IMAGE_PIXELS = None

MTG_BACK_URL = "https://backs.scryfall.io/png/0/a/0aeebaf5-8c7d-4636-9e82-8c27447861f7.png"
MPC_BLEED_IN = (2.72, 3.70)  # typical MPCFill image size including bleed
CARD_IN = (2.5, 3.5)
MTG_BACK = {"id": "sf:mtg-back", "source": "official", "faces": [{"url": MTG_BACK_URL}]}

jobs: dict[str, dict] = {}
_queue: asyncio.Queue | None = None
_running = False                                 # a PDF job is being generated
_ahead: asyncio.Task | None = None               # background preparation
_inflight: dict[str, asyncio.Task] = {}          # art being prepared, by cache key
_download_slots = asyncio.Semaphore(DOWNLOADS)
_prepare_slots = asyncio.Semaphore(PREPARERS)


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


def prepare_ahead(project_id: str) -> None:
    """Prepare a project's art in the background once it has been left alone for a moment."""
    global _ahead
    if not PREPARE_AHEAD:
        return
    if _ahead and not _ahead.done():
        _ahead.cancel()
    _ahead = asyncio.create_task(_prepare_ahead(project_id))


async def _prepare_ahead(project_id: str) -> None:
    await asyncio.sleep(4)
    if _running:
        return
    try:
        project = store.load(project_id)
        target, do_upscale = _target(project["settings"])
        arts = {_prepared_path(art, target, do_upscale): art
                for card in project["cards"] for art in card["faces"] if art}
        if project["settings"].get("back") == "mtg":
            arts[_prepared_path(MTG_BACK, target, do_upscale)] = MTG_BACK
        todo = [art for path, art in arts.items() if not path.exists()]
        # A few at a time, so a cancelled run (the user is still editing) stops soon.
        for i in range(0, len(todo), PREPARERS):
            await asyncio.gather(*(_prepare(a, target, do_upscale) for a in todo[i:i + PREPARERS]),
                                 return_exceptions=True)  # a failure is reported by the real job
        if todo:
            await asyncio.to_thread(upscale.release)
    except (KeyError, ValueError):
        pass  # deleted meanwhile, or an unknown template


def prune_cache() -> None:
    """Drop the least recently used art once the cache exceeds CACHE_LIMIT_GB."""
    files = []
    for d in (SOURCE_CACHE, PREPARED_CACHE):
        for f in d.iterdir():
            st = f.stat()
            files.append((st.st_mtime, st.st_size, f))
    size, limit = sum(f[1] for f in files), CACHE_LIMIT_GB * 1e9
    for _mtime, n, f in sorted(files, key=lambda x: x[0]):
        if size <= limit:
            break
        f.unlink(missing_ok=True)
        size -= n


async def worker() -> None:
    global _running
    while True:
        job_id = await queue().get()
        job = jobs[job_id]
        _running = True
        if _ahead and not _ahead.done():
            _ahead.cancel()  # the job does the same work; art already in progress is shared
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
            _running = False
            queue().task_done()


def _target(settings: dict) -> tuple[tuple[int, int], bool]:
    """Pixel size of one card, and whether art is upscaled to reach it."""
    template = get_template(settings["template"])
    if template is None:
        raise ValueError(f"Unknown template {settings['template']}")
    card_in = card_size_inches(template) if template["kind"] != "specialty" else CARD_IN
    ppi = int(settings["ppi"])
    return (round(card_in[0] * ppi), round(card_in[1] * ppi)), \
        bool(settings.get("upscale")) and upscale.available()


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

    ppi = int(settings["ppi"])
    target, do_upscale = _target(settings)

    # Fail now, not after minutes of upscaling, if a sheet cannot fit in memory.
    avail = _available_mb()
    if avail is not None and avail < sheet_cost_mb(ppi) * 0.9:
        await asyncio.to_thread(upscale.release)  # it may be loaded from preparing ahead
        avail = _available_mb()
    if avail is not None and avail < sheet_cost_mb(ppi) * 0.9:
        fits = [d for d in (600, 300) if d < ppi and sheet_cost_mb(d) * 0.9 <= avail]
        hint = f"Choose {fits[0]} DPI" if fits else "Stop other containers"
        raise RuntimeError(
            f"Not enough memory for {ppi} DPI: the layout step needs about {sheet_cost_mb(ppi)} MB and only {avail} MB "
            f"is free in Docker. {hint}, or give Docker more memory (see Memory in the README).")

    work = Path(tempfile.mkdtemp(prefix="job-"))
    front, ds, back = work / "front", work / "double_sided", work / "back"
    for d in (front, ds, back):
        d.mkdir()

    # Without back pages there is nowhere to print second faces, and create_pdf.py refuses them.
    only_fronts = settings.get("back") == "none"
    faces = [(ci, fi, card) for ci, card in enumerate(project["cards"])
             for fi in range(1 if only_fronts else len(card["faces"])) if card["faces"][fi]]
    prepared: dict[tuple[int, int], Path] = {}
    try:
        async def prepare(ci: int, fi: int, card: dict) -> None:
            label = card["face_names"][fi] if fi < len(card["face_names"]) else card["name"]
            try:
                prepared[(ci, fi)] = await _prepare(card["faces"][fi], target, do_upscale)
            except Exception as e:
                raise RuntimeError(f"Could not prepare the art for {label}: {e or e.__class__.__name__}") from e
            job["progress"] = len(prepared) / len(faces) * 0.75
            _log(job, f"Prepared art {len(prepared)} of {len(faces)} ({label})")

        tasks = [asyncio.create_task(prepare(*f)) for f in faces]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()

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

        if not only_fronts:
            back_src = store.project_dir(project["id"]) / "custom_back.png"
            if settings.get("back") == "custom" and back_src.exists():
                img = Image.open(back_src)
                _finish(img, target).save(back / "back.jpg", quality=95)
            else:
                _log(job, "Preparing card back")
                _place(await _prepare(MTG_BACK, target, do_upscale), back / "back.jpg")

        out_dir = store.project_dir(project["id"]) / "pdfs"
        out_dir.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_name = f"{stamp}-{template['id']}.pdf"
        out_path = out_dir / out_name

        base_args = [*pdf_args(template),
                     "--registration", str(settings.get("registration", "4")),
                     "--ppi", str(ppi), "--quality", str(int(settings.get("quality", 100)))]
        if only_fronts:
            base_args.append("--only_fronts")
        if settings.get("extend_corners"):
            base_args += ["--extend_corners", settings["extend_corners"]]
        if settings.get("label"):
            base_args += ["--label", settings["label"]]

        await asyncio.to_thread(upscale.release)
        await _layout(job, ppi, work, out_path, [
            "--front_dir_path", str(front), "--back_dir_path", str(back),
            "--double_sided_dir_path", str(ds), *base_args], len(list(front.iterdir())))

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


async def _layout(job: dict, ppi: int, work: Path, out_path: Path, args: list[str], cards: int) -> None:
    """Run create_pdf.py (through app.scm_runner) and follow its progress."""
    avail = _available_mb()
    tmp = work / "out.pdf"
    args = [*args, "--output_path", str(tmp)]
    _log(job, "Laying out pages with silhouette-card-maker")
    job["log"].append("create_pdf.py " + " ".join(a if " " not in a else f'"{a}"' for a in args))
    spare = avail is not None and avail > sheet_cost_mb(ppi) * 1.5
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "app.scm_runner", *args, cwd=str(APP_ROOT),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "MPLBACKEND": "Agg", "PYTHONUNBUFFERED": "1", "PYTHONPATH": str(APP_ROOT),
             "SCM_SPOOL_DIR": str(work), "SCM_BACKGROUND_ENCODE": "1" if spare else "0"})
    lines: list[str] = []
    try:
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            lines.append(line)
            m = re.match(r"Image (\d+):", line)
            if m:
                job["progress"] = 0.75 + 0.23 * min(int(m[1]) / max(cards, 1), 1)
                job["message"] = f"Laying out card {m[1]} of {cards}"
        code = await proc.wait()
    finally:
        if proc.returncode is None:
            proc.kill()
    text = "\n".join(lines)
    job["log"].append(text[-2000:])
    if code == -9:
        raise RuntimeError(
            f"create_pdf.py ran out of memory ({ppi} DPI needs about {sheet_cost_mb(ppi)} MB; "
            f"{avail if avail is not None else 'unknown'} MB was free). Lower the print DPI, stop other "
            "containers, or give Docker more memory.")
    if code != 0 or not tmp.exists():
        raise RuntimeError(f"create_pdf.py exited with code {code}: {text[-400:]}")
    await asyncio.to_thread(shutil.move, str(tmp), str(out_path))


def _place(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy(src, dst)


async def _source_file(art: dict, face: dict) -> Path:
    key = hashlib.sha256((art["id"] + "|" + (face.get("url") or face.get("identifier") or "")).encode()).hexdigest()
    path = SOURCE_CACHE / key
    if path.exists():
        _touch(path)
        return path
    async with _download_slots:
        if face.get("identifier"):
            data = await sources.download_mpcfill(face["identifier"])
        else:
            data = await sources.download(face["url"])
    await asyncio.to_thread(_write, path, data)
    return path


def _write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _touch(path: Path) -> None:
    """Mark a cached file as recently used, for prune_cache."""
    try:
        os.utime(path)
    except OSError:
        pass


def _prepared_path(art: dict, target: tuple[int, int], do_upscale: bool) -> Path:
    face = art["faces"][0]
    key = hashlib.sha256(f"{art['id']}|{face.get('url') or face.get('identifier')}|{target}|{do_upscale}|v2"
                         .encode()).hexdigest()
    return PREPARED_CACHE / f"{key}.jpg"


async def _prepare(art: dict, target: tuple[int, int], do_upscale: bool) -> Path:
    """Print-ready file for one card face. Work on the same art is shared between callers,
    and keeps going if one of them is cancelled."""
    out = _prepared_path(art, target, do_upscale)
    if out.exists():
        _touch(out)
        return out
    task = _inflight.get(out.name)
    if task is None:
        task = _inflight[out.name] = asyncio.create_task(_prepare_new(art, target, do_upscale, out))

        def finished(t: asyncio.Task) -> None:
            _inflight.pop(out.name, None)
            if not t.cancelled():
                t.exception()  # mark as seen, in case every caller was cancelled
        task.add_done_callback(finished)
    return await asyncio.shield(task)


async def _prepare_new(art: dict, target: tuple[int, int], do_upscale: bool, out: Path) -> Path:
    source = await _source_file(art, art["faces"][0])
    async with _prepare_slots:
        await asyncio.to_thread(_render, source, art.get("source") == "community", target, do_upscale, out)
    return out


def _render(source: Path, has_bleed: bool, target: tuple[int, int], do_upscale: bool, out: Path) -> None:
    img = _open_normalised(source, has_bleed)
    if do_upscale and img.width < target[0] * 0.92:
        img = upscale.upscale_x4(img)
    tmp = out.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    _finish(img, target).save(tmp, "JPEG", quality=95, subsampling=0)
    tmp.replace(out)


def _open_normalised(source: Path, has_bleed: bool) -> Image.Image:
    img = Image.open(source)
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
