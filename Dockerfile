FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ffmpeg = audio decoding + effects, libopus/libsodium = Discord voice, ca-certificates = HTTPS
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libopus0 libsodium23 ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# deno = JavaScript runtime that yt-dlp uses to solve YouTube's JS challenges (single static binary)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN useradd --create-home --uid 10001 bot && mkdir -p /app/data && chown -R bot:bot /app
USER bot

EXPOSE 10000
CMD ["python", "bot.py"]
