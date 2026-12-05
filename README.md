# ◈ UNLOGICAL MUSIC

A Discord music bot with Hinglish-aware search, live audio effects, DJ controls, playlists and a sci-fi UI.
Python 3.11+ · discord.py 2.7+ · yt-dlp · FFmpeg · free-first (Render free tier supported).

## Free-tier limitations (read this first)

- **Render free is not 24/7.** The service sleeps after ~15 min without inbound HTTP traffic and gets ~750 free instance-hours/month. An uptime pinger on `/health` keeps it awake but is a workaround, not a guarantee. Redeploys and restarts drop voice connections (queues are restored when possible, see below).
- **YouTube often blocks data-centre IPs** (Render, AWS...). You may see "bot check" errors. Mitigations: automatic SoundCloud fallback (on by default), optional `YT_COOKIES_B64` (use a throw-away account, can violate YouTube ToS), optional `YT_PROXY`, or run the bot at home / on an always-free VM where the IP is cleaner. **No setup can promise YouTube will always work.**
- **Free CPU is tiny (~0.1 vCPU).** Plain playback is fine; effects, several servers at once, or heavy load can stutter.
- **Render's disk is ephemeral.** SQLite data (settings, playlists, favourites, history, queue snapshots) is wiped on every restart. For real persistence set `DATABASE_URL` to a Postgres database (Neon, Supabase, ...; check their own free-plan limits).

## External services

| Service | Needed? | Notes |
|---|---|---|
| Discord bot application | **Required** | Free |
| FFmpeg, libopus, deno | **Required** | Installed by the Dockerfile (deno = JS runtime yt-dlp needs for YouTube) |
| YouTube / SoundCloud | **Required** (audio source) | Public media only, via yt-dlp. No audio server (Lavalink) needed |
| Postgres (`DATABASE_URL`) | Optional | Persistence across restarts |
| Uptime pinger (UptimeRobot etc.) | Optional | Keeps Render free awake |
| AI endpoint (`AI_API_KEY`...) | Optional | Rewrites hard queries. OpenAI-compatible API; some providers have free tiers, others are paid. Not needed for normal search |

Spotify / Apple Music links **do not provide audio** and are never decrypted or bypassed. A Spotify *track* link is only used to read its public title (oEmbed) and search YouTube/SoundCloud for it, with a confirmation menu. Apple Music links are rejected.

## Setup

1. [Discord Developer Portal](https://discord.com/developers/applications) → New Application → Bot → copy the token.
   Invite with scopes `bot` + `applications.commands` and permissions View Channels, Send Messages, Embed Links, Connect, Speak (`/invite` generates the link once the bot runs).
   Prefix commands (`u!play`) additionally need the *Message Content Intent* enabled in the portal and `ENABLE_PREFIX_COMMANDS=true`. Slash commands and `@bot play ...` work without it.
2. **Local:** install Python 3.11+, FFmpeg, libopus and [deno](https://deno.com), then
   ```bash
   python -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env     # fill DISCORD_TOKEN (and OWNER_IDS)
   python bot.py
   ```
   Or with Docker: `docker build -t unlogical-music . && docker run --env-file .env -p 10000:10000 unlogical-music`
3. **Render:** push this repo to GitHub as `UNLOGICAL-MUSIC` → Render → New → Blueprint → select the repo (`render.yaml` is picked up). Fill the `sync: false` variables (at minimum `DISCORD_TOKEN`) in the dashboard. Optionally point an uptime monitor at `https://<your-service>.onrender.com/health`.

Never commit `.env` or tokens; all secrets are read from environment variables and redacted from logs.
Rebuild/redeploy now and then: yt-dlp needs frequent updates to keep working with YouTube.

## Features

- **Playback:** `/play /playnext /search /pause /resume /skip /skipto /previous /stop /seek /forward /rewind /volume /nowplaying /join /leave`
- **Queue:** `/queue /clear /remove /move /shuffle /repeat (off|track|queue) /autoplay`
- **Playlists / favourites / history:** `/playlist (list|create|add|view|remove|rename|save|play|delete)`, `/favorite (list|add|remove|play)`, `/history`
- **Effects (real FFmpeg filters):** `/effect (bass|nightcore|vaporwave|8d|karaoke|normalize|speed|pitch|eq|eqband|reset|status)`
- **DJ & server settings:** `/dj (status|role|only|voteskip|forceskip)`, `/settings (show|musicchannel|announce|defaultvolume|reset)`
- **Info:** `/help` (interactive command center), `/profile`, `/stats`, `/ping`, `/invite`; **owner:** `/owner (servers|sync|blacklist|unblacklist|leave|shutdown)`
- **Now Playing panel:** artwork, requester, progress bar, effect list and buttons (prev / pause / skip / stop / loop / shuffle / volume / favourite / queue + effects menu).
- **Isolation & safety:** one player per server; cooldowns; input validation; SSRF-safe URL checks (public http/https only); FFmpeg protocol whitelist; allowed-mentions disabled; interaction-timeout handling; graceful SIGTERM shutdown.
- **Voice reliability:** discord.py auto-reconnect, idle/alone/disconnect cleanup, early-stream-failure retry (re-resolves expired stream URLs), queue snapshots restored after restarts when a listener is still in the channel (needs a persistent DB to survive Render restarts).

### Intelligent search

`/play` first parses the text locally (no paid API): English/Hindi (Devanagari)/Hinglish, misspelled artists (`arjit sing`), moods (`sad`, `udaas`, `pyar`...), eras (`purana`, `90s`), and patterns like `Arijit ka sad song`, `purana Salman Khan romantic song`, `Kesariya Brahmastra wala`. It searches, ranks the results and **plays automatically only when one clear song matches**; otherwise you get a menu to choose from (vague requests such as artist + mood always show the menu). Optional AI rewriting is used only when configured and only for hard queries.
Limits: knowledge of artists is a built-in list (about 55); unknown artists/movies still work via normal search but with less intent parsing.

### Effects: what is real

Each effect is an FFmpeg filter chain passed to the live stream (the stream restarts at the same position when you change them): bass (`bass`), nightcore/vaporwave (sample-rate shift), 8D (`apulsator`), karaoke (`stereotools` centre reduction), equalizer (5 bands), speed (`atempo`), pitch (resample + tempo compensation), normalizer (`dynaudnorm`). Panels only list effects that are in the running chain. **Karaoke is approximate**: it reduces centre-panned vocals, it cannot remove them cleanly from every song. Effects cost CPU.

## Environment variables

See `.env.example` (every variable is documented there). Only `DISCORD_TOKEN` is required.

## Project layout

```
bot.py                 entry point (bot class, health server, shutdown)
unlogical/audio.py     effect state + FFmpeg filter chains
unlogical/player.py    per-server player, queue, recovery
unlogical/sources.py   yt-dlp search / resolve / SoundCloud fallback
unlogical/smart_search.py  Hinglish query parsing, ranking, optional AI
unlogical/db.py        SQLite / Postgres persistence
unlogical/views.py, theme.py   Discord UI
unlogical/cogs/        music, playlists, effects, settings, profile, help, owner
tests/                 unit tests:  python -m unittest discover -s tests -t .
```

## What was tested, and what was not

Tested in the build environment (no network, no Discord): unit tests for search parsing/ranking, effect chains, database, utilities and secret redaction; **every effect chain was run through real FFmpeg** (output durations, seeking, HTTP headers, `file://` blocked by the protocol whitelist, karaoke attenuation measured); the player state machine (queue, skip, repeat, seek, effect restart, early-end retry, vote-skip, snapshot restore, cleanup) was driven with a fake voice client; every command/help entry was checked for registration, unique names and valid `@describe` parameters.

**Not tested here (needs your environment):** a real Discord connection and voice playback (including Discord's DAVE end-to-end voice encryption, which discord.py 2.7+ with `davey` is documented to support), live YouTube/SoundCloud extraction through yt-dlp, the Postgres backend, the optional AI endpoint, Spotify oEmbed, and the Render deployment. If something fails there, check the logs first: startup logs report missing FFmpeg/libopus/JS runtime.

## Troubleshooting

- *"YouTube is blocking this server"* → see limitations above; try cookies/proxy or host elsewhere.
- *Commands not showing* → wait a minute after the first start, or run `/owner sync`; use `DEV_GUILD_ID` for instant updates while testing.
- *No sound / voice errors* → check the Connect/Speak permissions, and that logs show no "libopus"/"FFmpeg" errors.
