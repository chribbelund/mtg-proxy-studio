import os
from pathlib import Path

SCM_DIR = Path(os.environ.get("SCM_DIR", "/opt/scm"))
MODEL_PATH = Path(os.environ.get("MODEL_PATH", "/opt/models/realesr-general-x4v3.onnx"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

PROJECTS_DIR = DATA_DIR / "projects"
CACHE_DIR = DATA_DIR / "cache"
SOURCE_CACHE = CACHE_DIR / "source"     # downloaded originals
PREPARED_CACHE = CACHE_DIR / "prepared"  # normalized + upscaled, keyed by art + dpi
HTTP_CACHE = CACHE_DIR / "http"

APP_USER = os.environ.get("APP_USER", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
UPSCALE_THREADS = int(os.environ.get("UPSCALE_THREADS", "0") or 0)

# Fetch and upscale a project's art in the background shortly after each edit.
PREPARE_AHEAD = os.environ.get("PREPARE_AHEAD", "1") != "0"
# Cached art beyond this is dropped at startup, least recently used first.
CACHE_LIMIT_GB = float(os.environ.get("CACHE_LIMIT_GB", "10") or 10)

USER_AGENT = "MTGProxyStudio/1.0"

# A card counts as "high DPI" when its source image reaches this at 2.5 x 3.5 in.
# Scryfall's best scans are 745 x 1040 px, which is ~298 DPI.
HIGH_DPI = 290

DEFAULT_SETTINGS = {
    "template": "a4-standard-borderless-v2",
    "registration": "4",
    "ppi": 600,
    "upscale": True,
    "quality": 100,
    "back": "mtg",          # mtg | custom | none
    "extend_corners": "",   # e.g. "1mm"; we already fill Scryfall's rounded corners
    "label": "",
    "import_tokens": False,      # add the tokens the cards make when importing
    "import_maybeboard": False,  # include maybeboard / considering cards when importing
}

for d in (PROJECTS_DIR, SOURCE_CACHE, PREPARED_CACHE, HTTP_CACHE):
    d.mkdir(parents=True, exist_ok=True)
