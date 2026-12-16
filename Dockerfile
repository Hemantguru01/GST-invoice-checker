# One image for both services. API (default):   docker run -p 127.0.0.1:8000:8000 -e API_KEY=... IMAGE
# Dashboard: see "Running with Docker" in README.md.

# --- build: install dependencies into a self-contained virtualenv -------------------------------
FROM python:3.12-slim-bookworm AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY requirements.txt constraints.txt ./
RUN python -m venv /opt/venv && /opt/venv/bin/pip install -r requirements.txt -c constraints.txt

# --- runtime ------------------------------------------------------------------------------------
FROM python:3.12-slim-bookworm
# Source repository (the remote of this project). The image also carries the AGPL-3.0 text in /app/LICENSE.
LABEL org.opencontainers.image.source="https://github.com/Hemantguru01/gst-invoice-checker-agent"
# Shared libraries OpenCV (used by the OCR engine) loads at import time.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libsm6 libxext6 \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 app

WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY LICENSE ./LICENSE
COPY app ./app
COPY frontend ./frontend
COPY data/reference ./data/reference
COPY .streamlit ./.streamlit
RUN mkdir -p /app/var && chown app:app /app/var

# Production by default: the API refuses to start without API_KEY and hides /docs.
# Everything private (uploads, database, reports) lives in the /app/var volume.
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ENVIRONMENT=production \
    DATA_DIR=/app/var \
    UPLOAD_DIR=/app/var/uploads \
    REPORTS_DIR=/app/var/reports \
    DATABASE_PATH=/app/var/invoices.db \
    HEALTHCHECK_URL=http://127.0.0.1:8000/health
USER app
VOLUME ["/app/var"]
EXPOSE 8000 8501
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request; urllib.request.urlopen(os.environ['HEALTHCHECK_URL'], timeout=4)"]

# One worker: the rate limiter and OCR concurrency limit are per process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-server-header"]
