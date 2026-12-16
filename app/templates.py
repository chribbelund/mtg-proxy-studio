"""Discover the cutting templates shipped with silhouette-card-maker.

Each `.studio3` file name encodes `<paper>-<card>[-borderless]-v<N>`, which maps
directly onto create_pdf.py's --paper_size / --card_size / --borderless options.
Specialty layouts (e.g. a4-commander) come from assets/layouts.json.
"""
import json
import re
from functools import lru_cache

from .config import SCM_DIR

_NAME = re.compile(r"^(?P<paper>[a-z0-9_]+)-(?P<card>[a-z0-9_]+?)(?P<borderless>-borderless)?-v(?P<version>\d+)$")


@lru_cache(maxsize=1)
def list_templates() -> list[dict]:
    root = SCM_DIR / "cutting_templates"
    layouts = json.loads((SCM_DIR / "assets" / "layouts.json").read_text(encoding="utf-8"))
    paper_names = set(layouts.get("paper_sizes", {}))
    out: list[dict] = []
    for path in sorted(list(root.glob("*.studio3")) + list(root.glob("borderless/*.studio3"))):
        m = _NAME.match(path.stem)
        if not m or m["paper"] not in paper_names:
            continue
        out.append({
            "id": path.stem,
            "kind": "standard",
            "paper": m["paper"],
            "card": m["card"],
            "borderless": bool(m["borderless"]),
            "version": int(m["version"]),
            "file": str(path.relative_to(root)).replace("\\", "/"),
        })
    for name, spec in layouts.get("specialty_layouts", {}).items():
        file = next(iter(root.rglob(f"{name}*.studio3")), None)
        out.append({
            "id": name,
            "kind": "specialty",
            "paper": spec.get("paper_size", {}).get("name", ""),
            "card": "specialty",
            "borderless": False,
            "version": spec.get("version", 1),
            "file": str(file.relative_to(root)).replace("\\", "/") if file else None,
        })
    return out


def get_template(template_id: str) -> dict | None:
    return next((t for t in list_templates() if t["id"] == template_id), None)


def card_size_inches(template: dict) -> tuple[float, float]:
    """Physical card size for a template, used for DPI math."""
    layouts = json.loads((SCM_DIR / "assets" / "layouts.json").read_text(encoding="utf-8"))
    if template["kind"] == "specialty":
        spec = layouts["specialty_layouts"][template["id"]]["card_size"]
    else:
        spec = layouts["card_sizes"].get(template["card"], {"width": "2.5in", "height": "3.5in"})
    return _to_in(spec["width"]), _to_in(spec["height"])


def _to_in(v: str) -> float:
    v = v.strip().lower()
    if v.endswith("mm"):
        return float(v[:-2]) / 25.4
    if v.endswith("in"):
        return float(v[:-2])
    return float(v) / 300.0


def pdf_args(template: dict) -> list[str]:
    if template["kind"] == "specialty":
        return ["--specialty", template["id"]]
    args = ["--paper_size", template["paper"], "--card_size", template["card"]]
    if template["borderless"]:
        args.append("--borderless")
    return args
