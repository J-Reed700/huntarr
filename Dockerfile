# huntarr — Music acquisition orchestrator, library console & Navidrome playlist mirror.
# Tiny on purpose: python-alpine + requests (+ PySocks for optional SOCKS proxies).
FROM python:3.12-alpine

LABEL org.opencontainers.image.title="Huntarr" \
      org.opencontainers.image.description="Self-hosted music acquisition orchestrator, beets web console, and Navidrome playlist mirror" \
      org.opencontainers.image.source="https://github.com/J-Reed700/huntarr" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN apk add --no-cache tzdata ffmpeg nodejs \
    && pip install --no-cache-dir --root-user-action=ignore -r /app/requirements.txt

COPY huntarr/ /app/huntarr/

# `docker exec huntarr huntarr <cmd>` — the operator CLI.
RUN printf '#!/bin/sh\nexec python3 -m huntarr.cli "$@"\n' > /usr/local/bin/huntarr \
    && chmod +x /usr/local/bin/huntarr

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=15s --start-period=30s --retries=3 \
    CMD ["huntarr", "health"]

ENTRYPOINT ["python3", "-m", "huntarr.scheduler"]
