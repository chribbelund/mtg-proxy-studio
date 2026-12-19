"""Build-time helper: collect what the browser needs to upscale art and lay out PDFs itself.

Runs in a Docker builder stage, so the finished app serves everything locally (no CDN).
Writes to the folder given as argument:

  pyodide/   Python for the browser, with Pillow, pydantic, click, matplotlib and friends
  ort/       ONNX Runtime Web, which runs the upscaling model on the graphics card
  scm.zip    silhouette-card-maker's page layout code, unmodified, with its license

Usage: python fetch_browser_assets.py <silhouette-card-maker checkout> <output folder>
"""
import hashlib
import json
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

PYODIDE = "314.0.8"
ORT = "1.31.1"
PACKAGES = ["pillow", "pydantic", "click", "matplotlib"]
PURE_PYTHON = ["natsort==8.4.0", "filetype==1.2.0"]  # not part of the Pyodide distribution

scm, out = Path(sys.argv[1]), Path(sys.argv[2])


def fetch(url: str, dest: Path, sha256: str | None = None) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "MTGProxyStudio-build"})
    with urllib.request.urlopen(request, timeout=120) as r:
        data = r.read()
    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
        raise SystemExit(f"checksum mismatch: {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    print(f"{len(data) / 1e6:6.2f} MB  {dest.name}", flush=True)


base = f"https://cdn.jsdelivr.net/pyodide/v{PYODIDE}/full/"
for name in ("pyodide.mjs", "pyodide.asm.mjs", "pyodide.asm.wasm", "python_stdlib.zip", "pyodide-lock.json"):
    fetch(base + name, out / "pyodide" / name)

lock = json.loads((out / "pyodide" / "pyodide-lock.json").read_text(encoding="utf-8"))["packages"]
todo, seen = list(PACKAGES), set()
while todo:
    name = todo.pop().replace("_", "-")  # the lock file mixes both spellings
    if name in seen:
        continue
    seen.add(name)
    package = lock[name]
    todo += package["depends"]
    fetch(base + package["file_name"], out / "pyodide" / package["file_name"], package["sha256"])

subprocess.run([sys.executable, "-m", "pip", "download", "--no-deps", "--only-binary=:all:",
                "-d", str(out / "pyodide"), *PURE_PYTHON], check=True)
wheels = sorted(p.name for p in (out / "pyodide").glob("*.whl") if p.name.startswith(("natsort-", "filetype-")))
(out / "packages.json").write_text(json.dumps({"names": PACKAGES, "wheels": wheels}), encoding="utf-8")

for name in ("ort.webgpu.bundle.min.mjs", "ort-wasm-simd-threaded.asyncify.mjs", "ort-wasm-simd-threaded.asyncify.wasm"):
    fetch(f"https://cdn.jsdelivr.net/npm/onnxruntime-web@{ORT}/dist/{name}", out / "ort" / name)

with zipfile.ZipFile(out / "scm.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for name in ("create_pdf.py", "utilities.py", "page_manager.py", "size_convert.py", "enums.py", "LICENSE.md"):
        z.write(scm / name, name)
    for f in sorted((scm / "assets").rglob("*")):
        if f.is_file():
            z.write(f, f.relative_to(scm).as_posix())
