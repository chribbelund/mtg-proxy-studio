"""What the browser needs to make a PDF: a plan of the sheets, and the original art files.

The work itself (upscaling, page layout) happens in the browser; see web/render.js.
"""
import asyncio
import hashlib
import os
import re
import shutil
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from . import sources, store
from .config import CACHE_DIR, CACHE_LIMIT_GB, SOURCE_CACHE
from .templates import card_size_inches, get_template, pdf_args

MTG_BACK = {"id": "sf:mtg-back", "source": "official", "faces": [
    {"url": "https://backs.scryfall.io/png/0/a/0aeebaf5-8c7d-4636-9e82-8c27447861f7.png"}]}
CARD_IN = (2.5, 3.5)

_downloading: dict[str, asyncio.Task] = {}
_slots = asyncio.Semaphore(6)


def plan(project: dict) -> dict:
    """Everything needed to print a project. Raises ValueError if it cannot be printed."""
    settings = project["settings"]
    template = get_template(settings["template"])
    if template is None:
        raise ValueError(f"Unknown template {settings['template']}")
    card_in = card_size_inches(template) if template["kind"] != "specialty" else CARD_IN
    ppi = int(settings["ppi"])
    # Without back pages there is nowhere to print second faces, and create_pdf.py refuses them.
    only_fronts = settings.get("back") == "none"

    cards, skipped = [], []
    for ci, card in enumerate(project["cards"]):
        faces = card["faces"]
        if not faces or not faces[0]:
            skipped.append(card["name"])
            continue
        names = card.get("face_names") or [card["name"]]
        second = faces[1] if len(faces) > 1 and not only_fronts else None
        slug = re.sub(r"[^a-z0-9]+", "-", card["name"].lower()).strip("-")[:40]
        entry = {"front": _art(faces[0], names[0]), "second": second and _art(second, names[-1])}
        # One file per copy; a second face has the same name in create_pdf.py's double_sided folder.
        cards += [{"file": f"{ci:03d}-{copy:02d}-{slug}.jpg", **entry} for copy in range(int(card.get("qty", 1)))]
    if not cards:
        raise ValueError("The project has no cards with art. Add cards before generating a PDF.")

    back = None
    if settings.get("back") == "custom" and (custom := store.project_dir(project["id"]) / "custom_back.png").exists():
        back = {"source": f"/api/projects/{project['id']}/back?v={custom.stat().st_mtime_ns}",
                "community": False, "label": "card back"}
    elif not only_fronts:
        back = _art(MTG_BACK, "card back")

    args = [*pdf_args(template), "--registration", str(settings.get("registration", "4")),
            "--ppi", str(ppi), "--quality", str(int(settings.get("quality", 100)))]
    if only_fronts:
        args.append("--only_fronts")
    if settings.get("extend_corners"):
        args += ["--extend_corners", settings["extend_corners"]]
    if settings.get("label"):
        args += ["--label", settings["label"]]

    return {"target": [round(card_in[0] * ppi), round(card_in[1] * ppi)], "upscale": bool(settings.get("upscale")),
            "cards": cards, "skipped": skipped, "back": back, "args": args,
            "record": {"template": template["id"], "registration": settings.get("registration"), "ppi": ppi,
                       "cards": len(cards), "upscaled": bool(settings.get("upscale"))}}


def _art(art: dict, label: str) -> dict:
    face = art["faces"][0]
    query = {"id": art["id"], **({"drive": face["identifier"]} if face.get("identifier") else {"url": face["url"]})}
    return {"source": f"/api/source?{urlencode(query)}", "community": art.get("source") == "community", "label": label}


async def source_file(art_id: str, url: str | None, drive: str | None) -> Path:
    """The original image, downloaded once and kept in the data volume."""
    if drive:
        if not re.fullmatch(r"[\w-]{10,100}", drive):
            raise ValueError("Not a Google Drive file id")
    elif not url or urlsplit(url).scheme != "https" or not (urlsplit(url).hostname or "").endswith(".scryfall.io"):
        raise ValueError("Only Scryfall and MPCFill images can be fetched")
    path = SOURCE_CACHE / hashlib.sha256(f"{art_id}|{url or drive}".encode()).hexdigest()
    if path.exists():
        os.utime(path)  # recently used, for prune_cache
        return path
    task = _downloading.get(path.name)
    if task is None:
        task = _downloading[path.name] = asyncio.create_task(_download(path, url, drive))

        def finished(t: asyncio.Task) -> None:
            _downloading.pop(path.name, None)
            if not t.cancelled():
                t.exception()  # mark as seen, in case every caller has gone
        task.add_done_callback(finished)
    await asyncio.shield(task)
    return path


async def _download(path: Path, url: str | None, drive: str | None) -> None:
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        async with _slots:
            if drive:
                await sources.download_mpcfill(drive, tmp)
            else:
                await sources.download(url, tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def prune_cache() -> None:
    """Drop the least recently used originals once the cache exceeds CACHE_LIMIT_GB."""
    # Earlier versions prepared art on the server; the browser keeps its own now.
    shutil.rmtree(CACHE_DIR / "prepared", ignore_errors=True)
    files = [(st.st_mtime, st.st_size, f) for f in SOURCE_CACHE.iterdir() for st in [f.stat()]]
    size, limit = sum(f[1] for f in files), CACHE_LIMIT_GB * 1e9
    for _mtime, n, f in sorted(files, key=lambda x: x[0]):
        if size <= limit:
            break
        f.unlink(missing_ok=True)
        size -= n
