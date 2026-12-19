"""Card data and art sources: Scryfall (official) and MPCFill (community)."""
import asyncio
import base64
import binascii
import contextvars
import hashlib
import json
import time
from pathlib import Path

import httpx

from .config import HTTP_CACHE, USER_AGENT

_client: httpx.AsyncClient | None = None
CACHE_TTL = 24 * 3600

MPCFILL = "https://mpcfill.com"
MPCFILL_IMAGE = ("https://script.google.com/macros/s/AKfycbw8laScKBfxda2Wb0g63gkYDBdy8NWNxINoC4xDOwnCQ3JMFdruam1M"
                 "dmNmN4wI5k4/exec?id=")


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json;q=0.9,*/*;q=0.8"},
            timeout=httpx.Timeout(60.0, connect=15.0),
            follow_redirects=True,
        )
    return _client


def _cache_path(key: str) -> Path:
    return HTTP_CACHE / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def _cache_get(key: str):
    p = _cache_path(key)
    if p.exists() and time.time() - p.stat().st_mtime < CACHE_TTL:
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            return None
    return None


def _cache_put(key: str, value) -> None:
    _cache_path(key).write_text(json.dumps(value), encoding="utf-8")


# --------------------------------------------------------------------------- Scryfall

class ScryfallBusy(Exception):
    """Scryfall kept answering 429 Too Many Requests."""


# Scryfall's limits: /cards/search, /cards/named, /cards/collection allow 2 requests per
# second; everything else 10. Each lane keeps its own spacing, and a 429 pauses both.
_LANES = {"slow": 0.55, "fast": 0.11}
_lane_last = {"slow": 0.0, "fast": 0.0}
_lane_lock = {"slow": asyncio.Lock(), "fast": asyncio.Lock()}
_cooldown_until = 0.0

# Background lookups step aside for anything the user is waiting for: they go one at a time,
# and only while no other request is in progress.
_is_background = contextvars.ContextVar("background", default=False)
_background_turn = asyncio.Lock()
_user_requests = 0


def _lane(url: str) -> str:
    return "slow" if any(p in url for p in ("/cards/search", "/cards/named", "/cards/collection")) else "fast"


async def _scryfall(method: str, url: str, **kw) -> httpx.Response:
    global _user_requests
    if _is_background.get():
        async with _background_turn:
            while _user_requests:
                await asyncio.sleep(0.1)
            return await _spaced_request(method, url, **kw)
    _user_requests += 1
    try:
        return await _spaced_request(method, url, **kw)
    finally:
        _user_requests -= 1


async def _spaced_request(method: str, url: str, **kw) -> httpx.Response:
    global _cooldown_until
    lane = _lane(url)
    for attempt in range(5):
        async with _lane_lock[lane]:
            now = time.monotonic()
            wait = max(_LANES[lane] - (now - _lane_last[lane]), _cooldown_until - now)
            if wait > 0:
                await asyncio.sleep(wait)
            _lane_last[lane] = time.monotonic()
        r = await client().request(method, url, **kw)
        if r.status_code != 429:
            return r
        try:
            retry = float(r.headers.get("retry-after", ""))
        except ValueError:
            retry = 5.0 * (attempt + 1)
        _cooldown_until = max(_cooldown_until, time.monotonic() + min(retry, 60))
    raise ScryfallBusy("Scryfall is rate-limiting requests right now. Wait a minute and try again.")


async def autocomplete(q: str) -> list[str]:
    if len(q) < 2:
        return []
    try:
        r = await _scryfall("GET", "https://api.scryfall.com/cards/autocomplete", params={"q": q})
    except ScryfallBusy:
        return []
    return r.json().get("data", []) if r.status_code == 200 else []


async def collection(identifiers: list[dict]) -> tuple[list[dict], list[dict]]:
    """Resolve up to any number of identifiers, 75 per request. Returns (found, not_found)."""
    async def fetch(chunk: list[dict]) -> dict:
        r = await _scryfall("POST", "https://api.scryfall.com/cards/collection", json={"identifiers": chunk})
        r.raise_for_status()
        return r.json()

    bodies = await asyncio.gather(*(fetch(identifiers[i:i + 75]) for i in range(0, len(identifiers), 75)))
    return [c for b in bodies for c in b.get("data", [])], [c for b in bodies for c in b.get("not_found", [])]


async def search_named_fuzzy(name: str) -> dict | None:
    r = await _scryfall("GET", "https://api.scryfall.com/cards/named", params={"fuzzy": name})
    return r.json() if r.status_code == 200 else None


async def find_token(name: str) -> dict | None:
    """A token by exact name (plain "Treasure", not "Dinosaur // Treasure")."""
    r = await _scryfall("GET", "https://api.scryfall.com/cards/search",
                        params={"q": f"!\"{name}\" (is:token or t:emblem)", "include_extras": "true"})
    if r.status_code != 200:
        return None
    data = r.json().get("data", [])
    exact = [c for c in data if c.get("name", "").lower() == name.lower()]
    return (exact or data or [None])[0]


def _oracle_of(p: dict) -> str | None:
    return p.get("oracle_id") or ((p.get("card_faces") or [{}])[0]).get("oracle_id")


async def _search_all(query: str) -> list[dict]:
    url = "https://api.scryfall.com/cards/search"
    params = {"q": query, "unique": "prints", "order": "released", "dir": "desc",
              "include_extras": "true", "include_variations": "true"}

    async def fetch(page: int) -> dict:
        r = await _scryfall("GET", url, params={**params, "page": page})
        if r.status_code == 404:
            return {}
        r.raise_for_status()
        return r.json()

    # The first page says how many there are; fetch the rest side by side. Request starts
    # are still spaced out by _scryfall.
    first = await fetch(1)
    data = first.get("data", [])
    pages = -(-first.get("total_cards", 0) // len(data)) if data and first.get("has_more") else 1
    rest = await asyncio.gather(*(fetch(n) for n in range(2, pages + 1)))
    return [_slim(c) for body in (first, *rest) for c in body.get("data", [])]


# The fields selection.py needs. Full card objects are several times larger, which adds up
# for cards like basic lands with hundreds of printings.
_PRINT_FIELDS = ("id", "oracle_id", "name", "lang", "layout", "image_status", "image_uris", "full_art",
                 "border_color", "frame", "frame_effects", "promo", "promo_types", "digital", "oversized",
                 "variation", "security_stamp", "set", "set_name", "set_type", "collector_number", "artist",
                 "released_at")


def _slim(card: dict) -> dict:
    out = {k: card[k] for k in _PRINT_FIELDS if k in card}
    if "image_uris" in out:
        out["image_uris"] = _slim_uris(out["image_uris"])
    if card.get("card_faces"):
        out["card_faces"] = [{k: _slim_uris(v) if k == "image_uris" else v for k, v in f.items()
                              if k in ("name", "oracle_id", "image_uris")} for f in card["card_faces"]]
    return out


def _slim_uris(uris: dict) -> dict:
    return {k: uris[k] for k in ("png", "large", "normal", "small") if k in uris}


async def prints_many(oracle_ids: list[str]) -> None:
    """Fetch and cache the English printings of many cards, 15 cards per search
    instead of one search each, to stay well inside Scryfall's rate limit."""
    todo = [o for o in dict.fromkeys(oracle_ids) if o and _cache_get(f"prints:{o}") is None]

    async def fetch(chunk: list[str]) -> None:
        query = "(" + " or ".join(f"oracleid:{o}" for o in chunk) + ") lang:en"
        groups: dict[str, list[dict]] = {o: [] for o in chunk}
        for p in await _search_all(query):
            o = _oracle_of(p)
            if o in groups:
                groups[o].append(p)
        for o, ps in groups.items():
            _cache_put(f"prints:{o}", ps)

    await asyncio.gather(*(fetch(todo[i:i + 15]) for i in range(0, len(todo), 15)))


_wanted: list[str] = []
_prefetcher: asyncio.Task | None = None


def prefetch_prints(oracle_ids: list[str]) -> None:
    """Load printings in the background so the art picker opens at once."""
    global _prefetcher

    async def run() -> None:
        _is_background.set(True)
        try:
            while _wanted:
                chunk = _wanted[:15]
                await prints_many(chunk)
                _wanted[:] = [o for o in _wanted if o not in chunk]
        except (ScryfallBusy, httpx.HTTPError):
            _wanted.clear()  # only a head start; the picker fetches what is missing

    _wanted.extend(o for o in oracle_ids if o not in _wanted)
    if _prefetcher is None or _prefetcher.done():
        _prefetcher = asyncio.create_task(run())


async def prints(oracle_id: str) -> list[dict]:
    """Every English printing of one card."""
    key = f"prints:{oracle_id}"
    cached = _cache_get(key)
    if cached is not None:
        return cached
    out = await _search_all(f"oracleid:{oracle_id} lang:en")
    _cache_put(key, out)
    return out


# --------------------------------------------------------------------------- Archidekt

class DeckError(Exception):
    pass


async def archidekt_deck(deck_id: str) -> dict:
    """Fetch a public (or unlisted) Archidekt deck through its JSON API."""
    try:
        r = await client().get(f"https://archidekt.com/api/decks/{deck_id}/")
    except httpx.HTTPError as e:
        raise DeckError(f"Could not reach Archidekt: {e}")
    if r.status_code in (403, 404):
        raise DeckError(f"Archidekt deck {deck_id} was not found or is private. Make it public or unlisted and try again.")
    if r.status_code != 200:
        raise DeckError(f"Archidekt returned HTTP {r.status_code} for deck {deck_id}.")
    return r.json()


async def moxfield_deck(public_id: str) -> dict:
    """Fetch a public (or unlisted) Moxfield deck through its JSON API."""
    try:
        r = await client().get(f"https://api2.moxfield.com/v3/decks/all/{public_id}")
    except httpx.HTTPError as e:
        raise DeckError(f"Could not reach Moxfield: {e}")
    if r.status_code in (401, 403, 404):
        raise DeckError(f"Moxfield deck {public_id} was not found or is private. Make it public or unlisted and try again.")
    if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
        raise DeckError(f"Moxfield refused the request (HTTP {r.status_code}). Export the deck as text and paste that instead.")
    return r.json()


# --------------------------------------------------------------------------- MPCFill

async def _mpcfill_sources() -> list[list]:
    cached = _cache_get("mpcfill:sources")
    if cached is None:
        r = await client().get(f"{MPCFILL}/2/sources/")
        r.raise_for_status()
        cached = [[s["pk"], True] for s in r.json()["results"].values()]
        _cache_put("mpcfill:sources", cached)
    return cached


async def mpcfill_search(names: list[str], card_type: str = "CARD") -> dict[str, list[dict]]:
    """Search MPCFill for several names at once. Returns name -> list of card dicts (dpi, thumbs...)."""
    names = [n for n in dict.fromkeys(n.strip() for n in names) if n]
    result: dict[str, list[dict]] = {}
    todo = []
    for n in names:
        cached = _cache_get(f"mpcfill:{card_type}:{n.lower()}")
        if cached is not None:
            result[n] = cached
        else:
            todo.append(n)
    if not todo:
        return result
    sources = await _mpcfill_sources()
    settings = {
        "searchTypeSettings": {"fuzzySearch": False, "filterCardbacks": False},
        "sourceSettings": {"sources": sources},
        "filterSettings": {"minimumDPI": 0, "maximumDPI": 1500, "maximumSize": 30,
                           "languages": [], "includesTags": [], "excludesTags": ["NSFW"]},
    }

    async def fetch(chunk: list[str]) -> None:
        try:
            r = await client().post(f"{MPCFILL}/2/editorSearch/", json={
                "searchSettings": settings,
                "queries": [{"query": _mpc_query(n), "cardType": card_type} for n in chunk],
            })
            r.raise_for_status()
            ids_by_query = r.json().get("results", {})
        except httpx.HTTPError:
            return
        all_ids = sorted({i for n in chunk for i in ids_by_query.get(_mpc_query(n), {}).get(card_type, [])})
        details: dict[str, dict] = {}
        complete = True

        async def fetch_details(ids: list[str]) -> None:
            nonlocal complete
            try:
                rr = await client().post(f"{MPCFILL}/2/cards/", json={"cardIdentifiers": ids})
                rr.raise_for_status()
                details.update(rr.json().get("results", {}))
            except httpx.HTTPError:
                complete = False

        await asyncio.gather(*(fetch_details(all_ids[j:j + 500]) for j in range(0, len(all_ids), 500)))
        for n in chunk:
            ids = ids_by_query.get(_mpc_query(n), {}).get(card_type, [])
            cards = [details[i] for i in ids if i in details]
            result[n] = cards
            if complete:
                _cache_put(f"mpcfill:{card_type}:{n.lower()}", cards)

    await asyncio.gather(*(fetch(todo[i:i + 20]) for i in range(0, len(todo), 20)))
    return result


def _mpc_query(name: str) -> str:
    # MPCFill indexes lower-case names without punctuation.
    return name.lower().replace(",", "").replace("'", "").strip()


async def download(url: str, dest: Path) -> None:
    async with client().stream("GET", url, headers={"Accept": "*/*"}) as r:
        r.raise_for_status()
        with dest.open("wb") as f:
            async for chunk in r.aiter_bytes():
                f.write(chunk)


async def download_mpcfill(identifier: str, dest: Path) -> None:
    """Full-resolution MPCFill image, via the same endpoint silhouette-card-maker uses.
    It answers in base64, decoded as it arrives to keep memory use low."""
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            async with client().stream("GET", MPCFILL_IMAGE + identifier, headers={"Accept": "*/*"}) as r:
                r.raise_for_status()
                rest = b""
                with dest.open("wb") as f:
                    async for chunk in r.aiter_bytes():
                        rest += chunk
                        whole = len(rest) // 4 * 4
                        f.write(base64.b64decode(rest[:whole], validate=True))
                        rest = rest[whole:]
                    f.write(base64.b64decode(rest, validate=True))
            return
        except (httpx.HTTPError, binascii.Error) as e:
            last_err = e
            await asyncio.sleep(2 * (attempt + 1))
    # Fall back to Google Drive's direct download.
    try:
        await download(f"https://drive.google.com/uc?id={identifier}&export=download", dest)
    except httpx.HTTPError:
        raise RuntimeError(f"MPCFill did not deliver this image: {last_err}")
