import asyncio
import base64
import io
import secrets
from contextlib import asynccontextmanager

import httpx
from fastapi import Body, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image

from . import decklist, pipeline, selection, sources, store, upscale
from .config import APP_PASSWORD, APP_USER, DEFAULT_SETTINGS, SCM_DIR, WEB_DIR
from .templates import list_templates


@asynccontextmanager
async def lifespan(app: FastAPI):
    await asyncio.to_thread(pipeline.prune_cache)
    task = asyncio.create_task(pipeline.worker())
    yield
    task.cancel()


app = FastAPI(title="MTG Proxy Studio", lifespan=lifespan)


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    """Optional login for hosting: set APP_USER and APP_PASSWORD."""
    if APP_PASSWORD and request.url.path != "/healthz":
        ok = False
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(user, APP_USER or user) and secrets.compare_digest(pw, APP_PASSWORD)
            except ValueError:
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="MTG Proxy Studio"'})
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        # Always revalidate the UI files so an updated container is picked up at once.
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/healthz")
def healthz():
    return {"ok": True}


# --------------------------------------------------------------------------- reference data

@app.get("/api/meta")
def meta():
    return {"templates": list_templates(), "defaults": DEFAULT_SETTINGS, "upscaler": upscale.available(),
            "memory_mb": pipeline._available_mb(),
            "sheet_cost_mb": {str(d): pipeline.sheet_cost_mb(d) for d in (300, 600, 800)}}


@app.get("/api/templates/{path:path}")
def template_file(path: str):
    root = (SCM_DIR / "cutting_templates").resolve()
    f = (root / path).resolve()
    if root not in f.parents or f.suffix != ".studio3" or not f.exists():
        raise HTTPException(404)
    return FileResponse(f, filename=f.name)


@app.get("/api/autocomplete")
async def autocomplete(q: str):
    return await sources.autocomplete(q)


# --------------------------------------------------------------------------- cards

@app.post("/api/resolve")
async def resolve(payload: dict = Body(...)):
    """Turn decklist text and/or Archidekt links into cards with a default art choice each."""
    text = payload.get("text", "")
    with_maybe = bool(payload.get("include_maybeboard"))
    with_tokens = bool(payload.get("include_tokens"))
    entries = decklist.parse(text, with_maybe, with_tokens)
    deck_names: list[str] = []
    try:
        for deck_id in decklist.archidekt_ids(text):
            deck = await sources.archidekt_deck(deck_id)
            deck_names.append(deck.get("name") or f"Archidekt deck {deck_id}")
            entries += decklist.from_archidekt(deck, with_maybe)
        for deck_id in decklist.moxfield_ids(text):
            deck = await sources.moxfield_deck(deck_id)
            deck_names.append(deck.get("name") or f"Moxfield deck {deck_id}")
            entries += decklist.from_moxfield(deck, with_maybe, with_tokens)
    except sources.DeckError as e:
        raise HTTPException(400, str(e))
    if not entries:
        bad = decklist.unsupported_links(text)
        if bad:
            raise HTTPException(400, "Only Archidekt and Moxfield deck links are supported. "
                                     "For other sites, paste the exported decklist text.")
        return {"cards": [], "not_found": [], "deck_names": deck_names}
    idents = []
    for e in entries:
        if e.get("scryfall_id"):
            idents.append({"id": e["scryfall_id"]})
        elif e["set"] and e["cn"]:
            idents.append({"set": e["set"], "collector_number": e["cn"]})
        else:
            idents.append({"name": e["name"].split(" // ")[0]})
    found, _missing = await sources.collection(idents)

    def name_matches(card, e):
        n = e["name"].split(" // ")[0].lower()
        names = [card["name"].lower()] + [f["name"].lower() for f in card.get("card_faces", [])]
        return n in names or card["name"].lower().startswith(n)

    def matches(card, e):
        if e.get("scryfall_id"):
            return card.get("id") == e["scryfall_id"]
        if e["set"] and e["cn"]:
            return card.get("set") == e["set"] and card.get("collector_number") == e["cn"] and name_matches(card, e)
        return name_matches(card, e)

    cards, not_found = [], []
    for e in entries:
        if e.get("token") and not e["set"]:
            tok = await sources.find_token(e["name"])
            if tok:
                cards.append((tok, e["qty"], None))
                continue
        sf = next((c for c in found if matches(c, e)), None)
        if sf is None and (e["set"] or e.get("scryfall_id")):
            # The printing didn't resolve: ignore it, look up by name.
            e["set"] = e["cn"] = e["scryfall_id"] = None
            sf = next((c for c in found if name_matches(c, e)), None)
        if sf is None:
            sf = await sources.search_named_fuzzy(e["name"])
        if sf is None:
            not_found.append(e["name"])
            continue
        pinned = sf if (e["set"] and e["cn"]) or e.get("scryfall_id") else None
        cards.append((sf, e["qty"], pinned))
    # Merge duplicates (one card can sit in several categories or boards).
    merged: dict[tuple, list] = {}
    for sf, q, p in cards:
        key = (_oracle(sf) if not p else sf["id"], bool(p))
        if key in merged:
            merged[key][1] += q
        else:
            merged[key] = [sf, q, p]
    if with_tokens:
        await _add_tokens(merged)
    # A printing named by the deck needs no lookup of the others to pick its art.
    await sources.prints_many([_oracle(sf) for sf, _q, p in merged.values() if not selection.usable_pin(p)])
    built = await asyncio.gather(*(selection.build_card(sf, q, p) for sf, q, p in merged.values()))
    sources.prefetch_prints([c["oracle_id"] for c in built if c["oracle_id"]])
    return {"cards": list(built), "not_found": not_found, "deck_names": deck_names}


def _oracle(sf: dict) -> str:
    return sf.get("oracle_id") or ((sf.get("card_faces") or [{}])[0]).get("oracle_id") or sf["id"]


async def _add_tokens(merged: dict) -> None:
    """Add one of each token (and emblem) the deck's cards make, per Scryfall's related cards."""
    have = {_oracle(sf) for sf, _q, _p in merged.values()}
    ids = []
    for sf, _q, _p in list(merged.values()):
        if selection.is_token(sf):
            continue  # a token lists other tokens as related; only real cards make tokens
        for part in sf.get("all_parts") or []:
            if part.get("component") == "token" and part.get("id") != sf.get("id"):
                ids.append(part["id"])
    if not ids:
        return
    tokens, _missing = await sources.collection([{"id": i} for i in dict.fromkeys(ids)])
    for tok in tokens:
        o = _oracle(tok)
        if o not in have:
            have.add(o)
            merged[(o, False)] = [tok, 1, None]


@app.get("/api/arts")
async def arts(oracle_id: str, faces: str, token: bool = False, source: str = ""):
    """All art options for one card: official printings and community uploads per face.
    `source` limits the answer to "official" or "community", so each can show when ready."""
    out = {}
    if source != "community":
        out["official"] = [selection.strip(o) for o in await selection.official_options({"oracle_id": oracle_id})]
    if source != "official":
        community = await selection.community_options([f for f in faces.split("||") if f], token)
        out["community"] = [[selection.strip(o) for o in face] for face in community]
    return out


# --------------------------------------------------------------------------- projects

@app.get("/api/projects")
def list_projects():
    return store.summaries()


@app.post("/api/projects")
def create_project(payload: dict = Body(default={})):
    return store.create(payload.get("name") or "Untitled deck")


@app.get("/api/projects/{pid}")
def get_project(pid: str):
    try:
        return store.load(pid)
    except KeyError:
        raise HTTPException(404, "Project not found")


@app.put("/api/projects/{pid}")
async def update_project(pid: str, payload: dict = Body(...)):
    try:
        project = store.load(pid)
    except KeyError:
        raise HTTPException(404, "Project not found")
    for key in ("name", "cards"):
        if key in payload:
            project[key] = payload[key]
    if "settings" in payload:
        project["settings"] = {**project["settings"],
                               **{k: v for k, v in payload["settings"].items() if k in DEFAULT_SETTINGS}}
    store.save(project)
    pipeline.prepare_ahead(pid)
    return {"updated": project["updated"]}


@app.delete("/api/projects/{pid}")
def delete_project(pid: str):
    store.delete(pid)
    return {"ok": True}


@app.post("/api/projects/{pid}/duplicate")
def duplicate_project(pid: str):
    try:
        return store.duplicate(pid)
    except KeyError:
        raise HTTPException(404, "Project not found")


@app.post("/api/projects/{pid}/back")
async def upload_back(pid: str, file: UploadFile = File(...)):
    data = await file.read()
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        raise HTTPException(400, "That file is not an image. Upload a PNG or JPG.")
    img.convert("RGB").save(store.project_dir(pid) / "custom_back.png")
    project = store.load(pid)
    project["settings"]["back"] = "custom"
    store.save(project)
    return {"ok": True}


@app.get("/api/projects/{pid}/back")
def get_back(pid: str):
    f = store.project_dir(pid) / "custom_back.png"
    if not f.exists():
        raise HTTPException(404)
    return FileResponse(f)


@app.post("/api/projects/{pid}/generate")
def generate(pid: str):
    try:
        store.load(pid)
    except KeyError:
        raise HTTPException(404, "Project not found")
    return pipeline.submit(pid)


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    job = pipeline.jobs.get(job_id)
    if not job:
        raise HTTPException(404)
    return job


@app.get("/api/projects/{pid}/jobs")
def project_jobs(pid: str):
    return [j for j in pipeline.jobs.values() if j["project_id"] == pid and j["status"] in ("queued", "running")]


@app.get("/api/projects/{pid}/pdfs/{name}")
def get_pdf(pid: str, name: str, download: bool = False):
    f = store.project_dir(pid) / "pdfs" / name
    if "/" in name or "\\" in name or not f.exists():
        raise HTTPException(404)
    project = store.load(pid)
    nice = f"{project['name']} - {name}".replace('"', "")
    return FileResponse(f, media_type="application/pdf",
                        filename=nice if download else None,
                        content_disposition_type="attachment" if download else "inline")


@app.delete("/api/projects/{pid}/pdfs/{name}")
def delete_pdf(pid: str, name: str):
    project = store.load(pid)
    project["pdfs"] = [p for p in project.get("pdfs", []) if p["file"] != name]
    f = store.project_dir(pid) / "pdfs" / name
    if "/" not in name and "\\" not in name and f.exists():
        f.unlink()
    return store.save(project)


@app.exception_handler(sources.ScryfallBusy)
async def scryfall_busy(_req, exc):
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.exception_handler(httpx.HTTPError)
async def upstream_error(_req, exc):
    host = getattr(getattr(exc, "request", None), "url", None)
    host = host.host if host else "a card database"
    return JSONResponse({"detail": f"{host} did not answer properly ({exc.__class__.__name__}). Try again in a moment."},
                        status_code=502)


@app.exception_handler(KeyError)
async def not_found(_req, _exc):
    return JSONResponse({"detail": "Not found"}, status_code=404)


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
