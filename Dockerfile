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
# Stage 2: the app, with silhouette-card-maker vendored at a pinned commit.
# ---------------------------------------------------------------------------
FROM python:3.12-slim

ARG SCM_REPO=https://github.com/Alan-Cha/silhouette-card-maker.git
ARG SCM_COMMIT=8dc7970730e174a4b56050cbc1f3df9a3ec049a6

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# silhouette-card-maker (the PDF engine). Its GUI-automation deps are skipped:
# they are only used by Windows-only helper scripts, not by create_pdf.py.
RUN git clone "$SCM_REPO" /opt/scm \
 && git -C /opt/scm checkout "$SCM_COMMIT" \
 && rm -rf /opt/scm/.git \
 && grep -viE '^(pyautogui|pywinauto)' /opt/scm/requirements.txt > /tmp/scm-req.txt \
 && pip install --no-cache-dir -r /tmp/scm-req.txt

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY --from=model /build/realesr-general-x4v3.onnx /opt/models/realesr-general-x4v3.onnx
COPY app /app/app
COPY web /app/web

ENV SCM_DIR=/opt/scm \
    MODEL_PATH=/opt/models/realesr-general-x4v3.onnx \
    DATA_DIR=/data \
    MPLBACKEND=Agg \
    MALLOC_ARENA_MAX=2 \
    PYTHONUNBUFFERED=1

WORKDIR /app
VOLUME ["/data"]
EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
