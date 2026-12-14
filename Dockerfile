FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CALWRANGLER_CONFIG=/config/config.yaml \
    CALWRANGLER_DB=/data/calwrangler.db \
    CALWRANGLER_HOST=0.0.0.0 \
    CALWRANGLER_PORT=8080

WORKDIR /app

# Create non-root user and persistent mount points
RUN useradd --create-home --uid 1000 calwrangler \
    && mkdir -p /config /data /secrets \
    && chown -R calwrangler:calwrangler /config /data /secrets /app

COPY pyproject.toml README.md LICENSE config.example.yaml ./
COPY src ./src

RUN pip install --no-cache-dir .

USER calwrangler
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4)" || exit 1

ENTRYPOINT ["calwrangler"]
CMD ["serve"]
