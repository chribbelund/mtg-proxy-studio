"""Turn Scryfall printings and MPCFill results into art options, and pick a default.

Default rule:
  1. Official (Scryfall) art with a high-resolution scan.
  2. Otherwise the community (MPCFill) art with the highest DPI, if it is high DPI.
  3. Otherwise whichever option has the most pixels (flagged as low resolution).
"""
import uuid

from . import sources
from .config import HIGH_DPI

SCRYFALL_PNG_WIDTH = 745  # Scryfall's "png" version: 745 x 1040, no bleed
SCRYFALL_LOWRES_WIDTH = 488
MPC_BLEED_WIDTH_IN = 2.72  # MPCFill images include ~1/8" bleed: 2.72 x 3.70 in


def _face_image(face_or_card: dict) -> dict | None:
    uris = face_or_card.get("image_uris")
    if not uris:
        return None
    return {"url": uris.get("png") or uris.get("large"), "thumb": uris.get("normal") or uris.get("small"),
            "small": uris.get("small")}


def is_double_faced(card: dict) -> bool:
    faces = card.get("card_faces") or []
    return len(faces) >= 2 and all(f.get("image_uris") for f in faces[:2])


def face_names(card: dict) -> list[str]:
    if is_double_faced(card):
        return [card["card_faces"][0]["name"], card["card_faces"][1]["name"]]
    return [card["name"].split(" // ")[0] if card.get("layout") in ("transform", "modal_dfc") else card["name"]]


def official_option(p: dict) -> dict | None:
    status = p.get("image_status")
    if status in ("missing", "placeholder"):
        return None
    if is_double_faced(p):
        faces = [_face_image(f) for f in p["card_faces"][:2]]
    else:
        img = _face_image(p)
        faces = [img] if img else []
    if not faces or not faces[0]:
        return None
    highres = status == "highres_scan"
    width = SCRYFALL_PNG_WIDTH if highres else SCRYFALL_LOWRES_WIDTH
    tags = []
    if p.get("full_art"):
        tags.append("full art")
    if p.get("border_color") == "borderless":
        tags.append("borderless")
    if "showcase" in (p.get("frame_effects") or []):
        tags.append("showcase")
    if "extendedart" in (p.get("frame_effects") or []):
        tags.append("extended")
    if p.get("promo"):
        tags.append("promo")
    if p.get("digital"):
        tags.append("digital")
    return {
        "id": f"sf:{p['id']}",
        "source": "official",
        "provider": "Scryfall",
        "title": f"{p.get('set_name', '')}",
        "subtitle": f"{p.get('set', '').upper()} #{p.get('collector_number', '')}",
        "artist": p.get("artist", ""),
        "released": p.get("released_at", ""),
        "dpi": round(width / 2.5),
        "highres": highres,
        "bleed": False,
        "tags": tags,
        "faces": faces,  # [{url, thumb}] front (and back for DFCs)
        "_rank": _official_rank(p, highres),
    }


FANCY_EFFECTS = {"showcase", "extendedart", "etched", "inverted", "shatteredglass", "textless", "lesson",
                 "spree", "colorshifted", "draft", "stamped"}
ODD_SET_TYPES = {"memorabilia", "funny", "token", "minigame", "alchemy", "treasure_chest", "vanguard", "planechase",
                 "archenemy", "box"}
# "The List" style reprint sheets carry a small stamp on the card face.
REPRINT_SHEETS = {"plst", "plist", "mb1", "fmb1", "pmb1", "ulst", "spg"}


def _official_rank(p: dict, highres: bool) -> tuple:
    """Prefer a high-res, paper, regular-frame printing from a normal set; newest first."""
    plain = not p.get("full_art") and p.get("border_color") in ("black", "white") \
        and not (FANCY_EFFECTS & set(p.get("frame_effects") or [])) and not p.get("promo") \
        and not p.get("variation")
    return (
        highres,
        not p.get("digital"),
        not p.get("oversized"),
        p.get("lang") == "en",
        p.get("set_type") not in ODD_SET_TYPES and p.get("set") not in REPRINT_SHEETS,
        "universesbeyond" not in (p.get("promo_types") or []) and p.get("security_stamp") != "triangle",
        plain,
        p.get("frame") in ("2015", "2003"),
        p.get("released_at", ""),
    )


def community_option(c: dict) -> dict:
    dpi = int(c.get("dpi") or 0)
    thumb = c.get("mediumThumbnailUrl") or c.get("smallThumbnailUrl")
    return {
        "id": f"mpc:{c['identifier']}",
        "source": "community",
        "provider": "MPCFill",
        "title": c.get("name", ""),
        "subtitle": c.get("sourceName") or c.get("source") or "",
        "artist": "",
        "released": c.get("dateCreated", ""),
        "dpi": dpi,
        "highres": dpi >= HIGH_DPI,
        "bleed": True,
        "tags": [t for t in (c.get("tags") or []) if t][:3],
        "language": c.get("language", "EN"),
        "size": c.get("size", 0),
        "faces": [{"url": None, "thumb": thumb, "small": c.get("smallThumbnailUrl"),
                   "identifier": c["identifier"]}],
        "_rank": (dpi >= HIGH_DPI, c.get("language", "EN") == "EN", dpi),
    }


def strip(opt: dict | None) -> dict | None:
    if opt is None:
        return None
    return {k: v for k, v in opt.items() if not k.startswith("_")}


def best_official(options: list[dict]) -> dict | None:
    return max(options, key=lambda o: o["_rank"], default=None)


def best_community(options: list[dict]) -> dict | None:
    return max(options, key=lambda o: o["_rank"], default=None)


async def official_options(card: dict) -> list[dict]:
    printings = await sources.prints(card["oracle_id"]) if card.get("oracle_id") else [card]
    opts = [o for o in (official_option(p) for p in printings) if o]
    opts.sort(key=lambda o: o["_rank"], reverse=True)
    return opts


TOKEN_LAYOUTS = {"token", "double_faced_token", "emblem"}


def is_token(card: dict) -> bool:
    return card.get("layout") in TOKEN_LAYOUTS


async def community_options(names: list[str], token: bool = False) -> list[list[dict]]:
    """One option list per face name."""
    found = await sources.mpcfill_search(names, "TOKEN" if token else "CARD")
    out = []
    for n in names:
        opts = [community_option(c) for c in found.get(n, [])]
        opts.sort(key=lambda o: o["_rank"], reverse=True)
        out.append(opts)
    return out


def choose(official: list[dict], community_by_face: list[list[dict]], n_faces: int) -> tuple[list[dict | None], str]:
    """Return (art per face, reason)."""
    off = best_official(official)
    if off and off["highres"]:
        return _official_faces(off, n_faces), "official"
    comm = [best_community(c) for c in community_by_face] + [None] * n_faces
    comm = comm[:n_faces]
    if comm[0] and comm[0]["highres"]:
        faces = list(comm)
        # A community front with no community back: use the official back if there is one.
        if n_faces > 1 and faces[1] is None and off:
            faces[1] = _official_faces(off, n_faces)[1]
        return faces, "community"
    if off:
        if comm[0] and comm[0]["dpi"] > off["dpi"]:
            return list(comm), "lowres"
        return _official_faces(off, n_faces), "lowres"
    if comm[0]:
        return list(comm), "lowres"
    return [None] * n_faces, "missing"


def _official_faces(opt: dict, n_faces: int) -> list[dict]:
    """Split one official printing into a per-face option (DFC prints carry both faces)."""
    out = []
    for i in range(n_faces):
        face = opt["faces"][i] if i < len(opt["faces"]) else opt["faces"][0]
        o = dict(opt)
        o["faces"] = [face]
        o["face_index"] = i
        out.append(o)
    return out


def usable_pin(pinned_print: dict | None) -> bool:
    """The decklist named an exact printing: honour it when it has a high-res scan,
    otherwise fall back to the usual choice."""
    pin = official_option(pinned_print) if pinned_print is not None else None
    return bool(pin and pin["highres"])


async def build_card(sf_card: dict, qty: int, pinned_print: dict | None = None) -> dict:
    names = face_names(sf_card)
    if usable_pin(pinned_print):
        return _card(sf_card, qty, names, _official_faces(official_option(pinned_print), len(names)), "pinned")
    official = await official_options(sf_card)
    community = [[] for _ in names]
    if not (official and official[0]["highres"]):
        community = await community_options(names, is_token(sf_card))
    faces, reason = choose(official, community, len(names))
    return _card(sf_card, qty, names, faces, reason)


def _card(sf_card: dict, qty: int, names: list[str], faces: list[dict | None], reason: str) -> dict:
    return {
        "uid": uuid.uuid4().hex[:12],
        "name": sf_card["name"],
        "oracle_id": sf_card.get("oracle_id"),
        "type_line": sf_card.get("type_line", ""),
        "token": is_token(sf_card),
        "qty": qty,
        "face_names": names,
        "faces": [strip(f) for f in faces],
        "reason": reason,   # official | community | lowres | missing | pinned | manual
        "manual": False,
    }
