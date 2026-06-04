# ─────────────────────────────────────────────────────────────────────────────
# cv-service Dockerfile
# ─────────────────────────────────────────────────────────────────────────────
# Installs PyTorch CPU-only FIRST (via index-url), then ultralytics on top.
# This keeps the image from pulling the GPU-enabled torch (~2 GB vs ~700 MB).
#
# YOLOv8n model weights (~6 MB) are downloaded at BUILD TIME so the container
# starts immediately without needing internet access at runtime.
# ─────────────────────────────────────────────────────────────────────────────

FROM python:3.11-slim

# System libs required by OpenCV headless
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libgl1 \
        libglib2.0-0 \
        libgomp1 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# ── Python deps ───────────────────────────────────────────────────────────────
# Install CPU-only PyTorch first (prevents GPU variant from being pulled in)
RUN pip install --no-cache-dir \
    "torch<2.6.0" "torchvision<0.21.0" \
    --index-url https://download.pytorch.org/whl/cpu

COPY cv_service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# ── Source code ───────────────────────────────────────────────────────────────
COPY shared/     /app/shared/
COPY cv_service/ /app/cv_service/

# ── Pre-download YOLOv8n weights (requires internet during docker build) ──────
ENV ULTRALYTICS_HOME=/app/weights
RUN python -c "from ultralytics import YOLO; YOLO('yolov8n.pt'); print('YOLOv8n weights ready')"

# ── Runtime env defaults (overridden by docker-compose.yml / .env) ────────────
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

CMD ["python", "-m", "cv_service.main"]
