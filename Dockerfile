# music-scout — Music acquisition orchestrator, library console & Navidrome playlist mirror.
# Tiny on purpose: python-alpine + requests (+ PySocks for optional SOCKS proxies).
FROM python:3.12-alpine

LABEL org.opencontainers.image.title="Music Scout" \
      org.opencontainers.image.description="Self-hosted music acquisition orchestrator, beets web console, and Navidrome playlist mirror" \
      org.opencontainers.image.source="https://github.com/J-Reed700/music-scout" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN apk add --no-cache tzdata ffmpeg nodejs su-exec \
    && pip install --no-cache-dir --root-user-action=ignore -r /app/requirements.txt \
    && addgroup -g 1000 music-scout \
    && adduser -D -u 1000 -G music-scout -h /home/music-scout -s /sbin/nologin music-scout

# Fail the build if yt-dlp's YouTube challenge solver did not install.
RUN python -c "import yt_dlp_ejs"

COPY music_scout/ /app/music_scout/
# Music Scout runs unprivileged and cannot write bytecode caches under /app at runtime.
RUN python -m compileall -q /app/music_scout

# The entrypoint drops root to the `music-scout` account (PUID/PGID); the operator
# CLI (`docker exec music-scout music-scout <cmd>`) does the same. Both are executable
# in git and COPY keeps the mode (no BuildKit-only --chmod needed).
COPY docker/entrypoint.sh /usr/local/bin/music-scout-entrypoint
COPY docker/music-scout-cli.sh /usr/local/bin/music-scout

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PUID=1000 \
    PGID=1000

EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=15s --start-period=30s --retries=3 \
    CMD ["music-scout", "health"]

ENTRYPOINT ["/usr/local/bin/music-scout-entrypoint"]
CMD ["python3", "-m", "music_scout.scheduler"]
