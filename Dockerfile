FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DSB_DB=/data/dsb.db

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# RapidOCR downloads its models on first use; fetch them at build time so the
# unprivileged app user needs no write access to site-packages at runtime.
RUN python -c "from PIL import Image; from rapidocr import RapidOCR; RapidOCR()(Image.new('RGB', (64, 32), 'white'), use_cls=False)"

COPY app ./app

# The SQLite database lives in /data; mount a volume there to keep it across container restarts.
RUN useradd --system --uid 10001 --home-dir /app app \
 && mkdir /data \
 && chown app /data
USER app
VOLUME /data

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/auth/info', timeout=3)"

# One worker: SQLite is the store and the login throttle is kept in memory. OCR runs in a thread.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
