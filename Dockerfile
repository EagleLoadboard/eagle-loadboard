# Eagle Load Board - production image (BOARD_MODE=listing_only by default).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=production \
    BOARD_MODE=listing_only \
    DATABASE_URL=sqlite:////var/data/eagle.db \
    EAGLE_UPLOAD_DIR=/var/data/uploads \
    EAGLE_DISABLE_POLLER=1 \
    EAGLE_ONLINE=0 \
    EAGLE_LLM_DISABLE=1 \
    EAGLE_EMAIL_PROVIDER=outbox \
    EAGLE_SMS_PROVIDER=outbox \
    PORT=8000

WORKDIR /srv/eagle
COPY requirements-prod.txt .
RUN pip install --no-cache-dir -r requirements-prod.txt

COPY app ./app
RUN useradd --system --uid 10001 --home /srv/eagle eagle \
 && mkdir -p /var/data/uploads && chown -R eagle:eagle /var/data /srv/eagle
USER eagle

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/healthz',timeout=4).status==200 else 1)"

# One worker: SQLite on a single persistent disk. Proxy headers so HTTPS from the platform's load balancer is honored.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --proxy-headers --forwarded-allow-ips='*' --no-server-header"]
