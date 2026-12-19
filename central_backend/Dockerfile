FROM python:3.11-slim

RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data

WORKDIR /app
COPY central_backend /app/central_backend

ENV HOST=0.0.0.0 PORT=8780 REALX_CENTRAL_DB=/data/realx_central.sqlite3
VOLUME ["/data"]
EXPOSE 8780

USER appuser

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8780/v1/health', timeout=3)" || exit 1

CMD ["python", "-m", "central_backend"]
