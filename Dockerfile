FROM python:3.12-slim-bookworm

LABEL org.opencontainers.image.source="https://github.com/sonmap/ppt_document_LLM"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/home/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       libreoffice-writer libreoffice-calc libreoffice-impress \
       poppler-utils fonts-noto-cjk fontconfig \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 app \
    && useradd -u 10001 -g 10001 -m -d /home/app app

WORKDIR /app
COPY requirements-runtime.txt .
RUN python -m pip install --no-cache-dir -r requirements-runtime.txt \
    && python -c "import sqlite3; c=sqlite3.connect(':memory:'); c.execute('CREATE VIRTUAL TABLE f USING fts5(t)')" \
    && soffice --version \
    && pdftoppm -v

COPY app.py .
COPY templates/ ./templates/
COPY static/ ./static/
RUN mkdir -p /app/data/pdf /app/data/ppt /app/data/xls /app/data/thumbs /app/data/vector_db \
    && chown -R 10001:10001 /app/data /home/app

USER 10001:10001
EXPOSE 8001
CMD ["python", "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
