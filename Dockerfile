# Niveshaay Utility Dashboard — single-container Dockerfile
# Suitable for EasyPanel / Render / Fly / any platform that builds from a Dockerfile.

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=5001

WORKDIR /app

# System deps:
#   libpq-dev, gcc      → psycopg2-binary build fallback
#   libgl1, libglib2.0-0 → pdfplumber image-extraction (and pdf2image if added later)
#   curl                → healthcheck
RUN apt-get update && apt-get install -y --no-install-recommends \
        libpq-dev \
        gcc \
        libgl1 \
        libglib2.0-0 \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Python deps first (better layer cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy app code
COPY . .

# Make sure the upload folder exists at runtime
RUN mkdir -p /app/static/uploads

EXPOSE 5001

# Optional healthcheck — `/login` should always return 200
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-5001}/login" || exit 1

# Single gunicorn worker with multiple threads so the in-process background
# scheduler (delivery data update) runs exactly once. Bump --threads if you
# need more concurrent users.
CMD ["sh", "-c", "gunicorn --workers 1 --threads 8 --timeout 600 --bind 0.0.0.0:${PORT:-5001} app:app"]
