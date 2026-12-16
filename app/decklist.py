"""Parse pasted decklists (MTGA/MTGO/Moxfield/Archidekt text) and Archidekt/Moxfield deck JSON."""
import re

_SECTION = re.compile(
    r"^(?://\s*)?(?P<name>deck|main ?deck|mainboard|main|sideboard|commanders?|companions?|maybeboard|maybe|"
    r"considering|tokens?|about|name .*)\s*:?\s*(\(\d+\))?$", re.I)
_MAYBE_SECTIONS = {"maybeboard", "maybe", "considering"}
_LINE = re.compile(
    r"^(?:(?P<qty>\d+)\s*x?\s+)?"          # 4 / 4x / 4 x
    r"(?P<name>.+?)"
    r"(?:\s+\((?P<set>[A-Za-z0-9]{2,6})\)(?:\s+(?P<cn>[A-Za-z0-9★\-]+))?)?"  # (M10) 146
    r"(?:\s+\*[A-Z]\*)?"                   # *F* foil markers
    r"(?:\s+\[[^\]]*\])?"                  # [tags]
    r"\s*$"
)

_ARCHIDEKT = re.compile(r"archidekt\.com/(?:api/)?decks/(\d+)", re.I)
_MOXFIELD = re.compile(r"moxfield\.com/decks/(?:all/)?([A-Za-z0-9_-]{6,})", re.I)
_URL = re.compile(r"^https?://|^www\.|^[a-z0-9.-]+\.(com|net|org|io)/", re.I)

# Moxfield boards that are part of the deck itself.
_MOX_DECK_BOARDS = ("commanders", "companions", "signatureSpells", "mainboard",
                    "attractions", "stickers", "contraptions", "planes", "schemes")
# In these formats the Moxfield sideboard is a list of options, not cards you play.
_MOX_SINGLETON_FORMATS = {"commander", "duelcommander", "oathbreaker", "brawl", "historicbrawl",
                          "standardbrawl", "paupercommander", "pauperedh", "predh", "commanderprecons"}


def archidekt_ids(text: str) -> list[str]:
    """Deck ids of every Archidekt link in the pasted text."""
    return list(dict.fromkeys(_ARCHIDEKT.findall(text)))


def moxfield_ids(text: str) -> list[str]:
    """Public ids of every Moxfield deck link in the pasted text."""
    return list(dict.fromkeys(_MOXFIELD.findall(text)))


def _is_deck_link(line: str) -> bool:
    return bool(_ARCHIDEKT.search(line) or _MOXFIELD.search(line))


def unsupported_links(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines() if _URL.match(l.strip()) and not _is_deck_link(l)]


def from_archidekt(deck: dict, include_maybeboard: bool = False) -> list[dict]:
    """Archidekt deck JSON -> entries. A card in any category left out of the deck
    (Maybeboard by default) is skipped, as Archidekt does, unless include_maybeboard."""
    excluded = set() if include_maybeboard else \
        {c["name"] for c in deck.get("categories", []) if not c.get("includedInDeck", True)}
    entries: list[dict] = []
    for item in deck.get("cards", []):
        if item.get("deletedAt"):
            continue
        cats = item.get("categories") or []
        if any(c in excluded for c in cats):
            continue
        card = item.get("card") or {}
        name = (card.get("oracleCard") or {}).get("name")
        if not name:
            continue
        entries.append({
            "name": name,
            "qty": int(item.get("quantity") or 1),
            "set": ((card.get("edition") or {}).get("editioncode") or "").lower() or None,
            "cn": card.get("collectorNumber"),
            "scryfall_id": card.get("uid"),
        })
    return entries


def from_moxfield(deck: dict, include_maybeboard: bool = False, include_tokens: bool = False) -> list[dict]:
    """Moxfield v3 deck JSON -> entries."""
    boards = deck.get("boards") or {}
    wanted = list(_MOX_DECK_BOARDS)
    fmt = (deck.get("format") or "").lower()
    if fmt not in _MOX_SINGLETON_FORMATS or include_maybeboard:
        wanted.append("sideboard")
    if include_maybeboard:
        wanted.append("maybeboard")
    if include_tokens:
        wanted.append("tokens")  # tokens the deck owner added by hand
    entries: list[dict] = []
    for board in wanted:
        for item in ((boards.get(board) or {}).get("cards") or {}).values():
            card = item.get("card") or {}
            if not card.get("name"):
                continue
            entries.append({
                "name": card["name"],
                "qty": int(item.get("quantity") or 1),
                "set": (card.get("set") or "").lower() or None,
                "cn": card.get("cn"),
                "scryfall_id": card.get("scryfall_id"),
            })
    return entries


def parse(text: str, include_maybeboard: bool = False, include_tokens: bool = False) -> list[dict]:
    entries: dict[tuple, dict] = {}
    section = "main"
    for raw in text.splitlines():
        line = raw.strip()
        if not line or _URL.match(line) or _is_deck_link(line):
            continue
        sec = _SECTION.match(line)
        if sec:
            section = sec["name"].lower()
            continue
        if line.startswith(("//", "#")):
            continue
        if section in _MAYBE_SECTIONS and not include_maybeboard:
            continue
        if section.startswith("token") and not include_tokens:
            continue
        m = _LINE.match(line)
        if not m:
            continue
        name = re.sub(r"\s+/{1,2}\s+", " // ", m["name"].strip())
        qty = int(m["qty"] or 1)
        key = (name.lower(), (m["set"] or "").lower(), m["cn"] or "")
        if key in entries:
            entries[key]["qty"] += qty
        else:
            entries[key] = {"name": name, "qty": qty, "set": (m["set"] or "").lower() or None, "cn": m["cn"],
                            "token": section.startswith("token")}
    return list(entries.values())
