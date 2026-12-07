#!/bin/sh
# Container entrypoint. yt-dlp breaks every few weeks when YouTube changes, so refresh it on each start.
# Disable with AUTO_UPDATE_YTDLP=false.
if [ "${AUTO_UPDATE_YTDLP:-true}" = "true" ]; then
  echo "[start] updating yt-dlp (set AUTO_UPDATE_YTDLP=false to skip)..."
  timeout 120 python -m pip install --user --quiet --upgrade --no-cache-dir "yt-dlp[default,curl-cffi]" \
    || echo "[start] yt-dlp update failed or timed out; continuing with the version baked into the image"
fi
exec python bot.py
