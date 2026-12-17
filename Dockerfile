FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8765 \
    AVAIL_DB=/data/availability.sqlite3 \
    TELEGRAM_CONFIG=/data/telegram.json \
    CHERRY_SQLITE=/cherrystudio/cherrystudio.sqlite \
    PRICING_FILE=/app/pricing.json \
    CAPABILITY_FILE=/app/capability.json

WORKDIR /app

COPY app.py index.html pricing.html config.html favicon.svg apple-touch-icon.png pricing.json capability.json ./

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8765

HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8765/api/health', timeout=3)" || exit 1

CMD ["python3", "app.py"]
