"""Projects are stored as one folder each: project.json, generated PDFs, custom back."""
import json
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from .config import DEFAULT_SETTINGS, PROJECTS_DIR

_lock = threading.Lock()
_ID = re.compile(r"^[a-f0-9]{12}$")


def _dir(pid: str) -> Path:
    if not _ID.match(pid):
        raise KeyError(pid)
    return PROJECTS_DIR / pid


def _file(pid: str) -> Path:
    return _dir(pid) / "project.json"


def create(name: str = "Untitled deck") -> dict:
    pid = uuid.uuid4().hex[:12]
    now = time.time()
    project = {"id": pid, "name": name, "created": now, "updated": now,
               "cards": [], "settings": dict(DEFAULT_SETTINGS), "pdfs": []}
    _dir(pid).mkdir(parents=True)
    save(project, touch=False)
    return project


def load(pid: str) -> dict:
    f = _file(pid)
    if not f.exists():
        raise KeyError(pid)
    p = json.loads(f.read_text(encoding="utf-8"))
    p["settings"] = {**DEFAULT_SETTINGS, **p.get("settings", {})}
    return p


def save(project: dict, touch: bool = True) -> dict:
    if touch:
        project["updated"] = time.time()
    with _lock:
        tmp = _file(project["id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(project, indent=1), encoding="utf-8")
        tmp.replace(_file(project["id"]))
    return project


def summaries() -> list[dict]:
    out = []
    for f in PROJECTS_DIR.glob("*/project.json"):
        try:
            p = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        cards = p.get("cards", [])
        thumbs = [c["faces"][0]["faces"][0].get("thumb") for c in cards
                  if c.get("faces") and c["faces"][0] and c["faces"][0].get("faces")][:5]
        out.append({
            "id": p["id"], "name": p["name"], "created": p["created"], "updated": p["updated"],
            "unique": len(cards), "total": sum(c.get("qty", 1) for c in cards),
            "needs_review": sum(1 for c in cards if c.get("reason") in ("community", "lowres", "missing")
                                and not c.get("manual")),
            "template": p.get("settings", {}).get("template"),
            "pdfs": len(p.get("pdfs", [])),
            "last_pdf": (p.get("pdfs") or [None])[-1],
            "thumbs": thumbs,
        })
    out.sort(key=lambda s: s["updated"], reverse=True)
    return out


def delete(pid: str) -> None:
    shutil.rmtree(_dir(pid), ignore_errors=True)


def duplicate(pid: str) -> dict:
    src = load(pid)
    p = create(src["name"] + " (copy)")
    p["cards"] = src["cards"]
    p["settings"] = src["settings"]
    back = _dir(pid) / "custom_back.png"
    if back.exists():
        shutil.copy(back, _dir(p["id"]) / "custom_back.png")
    return save(p)


def project_dir(pid: str) -> Path:
    return _dir(pid)
