# Aiku File to Link

Original Python Telegram bot and HTTP byte-range streaming server built with **wzgram**, **aiohttp**, and **MongoDB** (`pymongo.AsyncMongoClient`).

## What it does

| File sent | Reply links | Buttons |
| :--- | :--- | :--- |
| **Video** (`.mp4`, `.mkv`, `.mov`, `.webm`, `.avi`, `.ts`, etc. — including `.mkv` sent as a document) | Direct download + **Aiku Player** stream | `▶️ Stream in Aiku` + `⬇️ Download` |
| **Everything else** (`.zip`, `.pdf`, `.apk`, `.jpg`, `.mp3`, etc.) | Direct download only | `⬇️ Download` |

If `AIKU_PLAYER_URL` is left empty, videos fall back to the built-in `/watch/f/<hash>/<name>` HTML5 player.

## Features

- **Zero-buffer streaming:** Serves HTTP `200`/`206` byte ranges directly from Telegram (`BIN_CHANNEL`) in 1 MiB chunks with CORS, `ETag`/`304`, `If-Range`, and RFC 5987 filenames.
- **Deduplicated links:** Canonical `/f/<20-char-hash>/<filename>` records stored in MongoDB reuse the same link when the same file is sent again.
- **Multi-client scaling:** Optional `MULTI_TOKEN1`, `MULTI_TOKEN2`, … distribute streams across multiple bot tokens.
- **HTML-safe formatting:** Escapes all filenames and dynamic text so underscores/brackets never break Telegram replies.
- **Commands:** `/start`, `/help`, `/about`, `/ping`, `/link [count]` (groups), plus owner-only `/status`, `/stats`, `/ban`, `/unban`, and `/broadcast`.

## Deploy on Railway

1. Create a **New Project → Deploy from GitHub repo** and pick `aikudev/aiku-filetolink` (auto-detects `Dockerfile`).
2. Open **Variables → Raw Editor** and set:
   ```env
   API_ID=12345678
   API_HASH=your_api_hash
   BOT_TOKEN=123456789:ABCdef...
   BIN_CHANNEL=-1001234567890
   OWNER_ID=123456789
   DATABASE_URL=mongodb+srv://user:pass@cluster.mongodb.net/AikuFileToLink?retryWrites=true&w=majority
   AIKU_PLAYER_URL=https://your-aiku-player.vercel.app
   HAS_SSL=True
   NO_PORT=True
   PORT=8080
   ```
   *(Leave `FQDN` empty — `RAILWAY_PUBLIC_DOMAIN` is detected automatically.)*
3. Open **Settings → Networking → Generate Domain** and target port `8080`.
4. Optionally set **Settings → Deploy → Healthcheck Path** to `/status`, then **Redeploy**.

## Run locally / Docker

```bash
docker build -t aiku-filetolink .
docker run -d --name aiku-filetolink -p 8080:8080 --env-file config.env aiku-filetolink
```

```bash
pip install -r requirements.txt
cp config.env.example config.env
python -m aiku_f2l
```

## Project Layout

```text
aiku_f2l/
├── __init__.py    # Version and uptime tracking
├── __main__.py    # Startup lifecycle, uvloop, graceful shutdown
├── config.py      # Environment validation and platform host detection
├── db.py          # Async MongoDB wrapper and atomic file dedup
├── media.py       # Media extraction, video classifier, Aiku URL builder
├── messages.py    # HTML replies and inline keyboards
├── player.html    # Minimal fallback HTML5 player
├── server.py      # aiohttp server, Range/ETag/CORS streaming
├── streamer.py    # 1 MiB Telegram chunk streamer and client pool
└── bot.py         # wzgram handlers and owner commands
```

## License

MIT License — see [LICENSE](LICENSE).
