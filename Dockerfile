# ---------------------------------------------------------------------------
# Stage 1: convert the Real-ESRGAN upscaling model to ONNX (needs torch, which
# is too heavy to ship in the final image).
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS model

RUN pip install --no-cache-dir torch==2.5.1 --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir "numpy<2.3" onnx==1.17.0
ADD https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth /build/realesr-general-x4v3.pth
COPY docker/export_onnx.py /build/export_onnx.py
RUN python /build/export_onnx.py /build/realesr-general-x4v3.pth /build/realesr-general-x4v3.onnx

# ---------------------------------------------------------------------------
# Stage 2: what runs in the browser: silhouette-card-maker at a pinned commit,
# Python for WebAssembly to run it, and ONNX Runtime Web for the upscaling.
# ---------------------------------------------------------------------------
FROM python:3.12-slim AS browser

ARG SCM_REPO=https://github.com/Alan-Cha/silhouette-card-maker.git
ARG SCM_COMMIT=8dc7970730e174a4b56050cbc1f3df9a3ec049a6

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN git clone "$SCM_REPO" /scm && git -C /scm checkout "$SCM_COMMIT"
COPY docker/fetch_browser_assets.py /build/fetch_browser_assets.py
RUN python /build/fetch_browser_assets.py /scm /vendor

# ---------------------------------------------------------------------------
# Stage 3: the server. It looks up cards and stores projects; nothing heavy.
# ---------------------------------------------------------------------------
FROM python:3.12-slim

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# The template list and the .studio3 files offered for download.
COPY --from=browser /scm/cutting_templates /opt/scm/cutting_templates
COPY --from=browser /scm/assets/layouts.json /opt/scm/assets/layouts.json
COPY --from=browser /scm/LICENSE.md /opt/scm/LICENSE.md
COPY --from=browser /vendor /opt/vendor
COPY --from=model /build/realesr-general-x4v3.onnx /opt/vendor/upscaler.onnx
COPY engine/scm_runner.py /opt/vendor/scm_runner.py
COPY app /app/app
COPY web /app/web

ENV SCM_DIR=/opt/scm \
    VENDOR_DIR=/opt/vendor \
    DATA_DIR=/data \
    MALLOC_ARENA_MAX=2 \
    PYTHONUNBUFFERED=1

WORKDIR /app
VOLUME ["/data"]
EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
