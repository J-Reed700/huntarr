# huntarr — Music acquisition orchestrator, library console & Navidrome playlist mirror.
# Tiny on purpose: python-alpine + requests (+ PySocks for optional SOCKS proxies).
FROM python:3.12-alpine

LABEL org.opencontainers.image.title="Huntarr" \
      org.opencontainers.image.description="Self-hosted music acquisition orchestrator, beets web console, and Navidrome playlist mirror" \
      org.opencontainers.image.source="https://github.com/J-Reed700/huntarr" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN apk add --no-cache tzdata ffmpeg nodejs su-exec \
    && pip install --no-cache-dir --root-user-action=ignore -r /app/requirements.txt \
    && addgroup -g 1000 huntarr \
    && adduser -D -u 1000 -G huntarr -h /home/huntarr -s /sbin/nologin huntarr

# Fail the build if yt-dlp's YouTube challenge solver did not install.
RUN python -c "import yt_dlp_ejs"

COPY huntarr/ /app/huntarr/
# Huntarr runs unprivileged and cannot write bytecode caches under /app at runtime.
RUN python -m compileall -q /app/huntarr

# The entrypoint drops root to the `huntarr` account (PUID/PGID); the operator
# CLI (`docker exec huntarr huntarr <cmd>`) does the same. Both are executable
# in git and COPY keeps the mode (no BuildKit-only --chmod needed).
COPY docker/entrypoint.sh /usr/local/bin/huntarr-entrypoint
COPY docker/huntarr-cli.sh /usr/local/bin/huntarr

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PUID=1000 \
    PGID=1000

EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=15s --start-period=30s --retries=3 \
    CMD ["huntarr", "health"]

ENTRYPOINT ["/usr/local/bin/huntarr-entrypoint"]
CMD ["python3", "-m", "huntarr.scheduler"]
