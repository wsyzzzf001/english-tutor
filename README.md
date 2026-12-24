# English Tutor — 英语口语 AI 外教

[![version](https://img.shields.io/badge/version-1.1.0-blue)](CHANGELOG.md)

A self-hosted, browser-based voice tutor for kids learning English. One teacher page, one admin dashboard, zero extra cost: **speech-to-text (faster-whisper) + LLM chat (any OpenAI-compatible API) + text-to-speech (edge-tts)** all run locally or on free tiers.

Works on an iPad (recommended), phone or desktop browser. No app, no login to a third-party service, no data leaves your own server except the chat/completion calls to the API you configure.

> 给一年级小朋友练英语口语用的实时语音 AI 老师：浏览器打开就能说话，支持中文翻译字幕、卡通老师、儿科语速/难度档位、家长（管理员）后台。

## Features

- **Real-time voice conversation** — push-to-talk / auto-listen loop with streaming replies (SSE) and instant TTS playback.
- **Gentle female voices** — 6 selectable `edge-tts` voices (`ava`, `emma`, `sonia`, `ana`, `michelle`, `emily`), adjustable speed (slow / normal / fast).
- **Bilingual captions** — every English sentence gets a Chinese translation underneath (same LLM key, extra call).
- **Kid-friendly levels** — L1–L4 difficulty, normalised in the system prompt so the teacher speaks in 2–4 words at L1 and full sentences at L4.
- **On-demand camera** — camera is off by default; it only snaps a single frame when the child says “look” / taps the camera button. Frames are never written to disk.
- **Per-child accounts and memory** — every child has an isolated account, level, speed, voice, teacher name/personality and a compressed progress memo; full transcripts are stored forever in SQLite.
- **Session timer** — default 15 minutes (configurable), countdown shown, auto-hangup.
- **Admin dashboard** — the parent account is the admin: add child accounts, set defaults (voice, speed, difficulty, session length, teacher name/personality), configure the LLM endpoint + API key + models and **test the connection**; all settings apply immediately without restart.
- **Zero extra cost** — ASR via local `faster-whisper`, TTS via `edge-tts`; you only need one API key for the teacher LLM.

## Architecture

```
Browser (app/static/index.html)  ──  HTTPS  ──▶  server.py (FastAPI)
      ▲                                         │
      │ audio (webm/opus)                       ├─ ASR: faster-whisper (local, CPU int8)
      │                                         ├─ LLM: OpenAI-compatible /chat/completions (streamed)
      └─ TTS audio + zh caption                 ├─ TTS: edge-tts (free Microsoft Edge voices)
                                                └─ SQLite: data/app.db
```

`server.py` listens with TLS on `127.0.0.1:$XM_INNER_PORT` (default 18181) and runs a tiny TCP sniffing proxy on `0.0.0.0:$XM_PORT` (default 8181) that forwards TLS traffic and redirects plain HTTP to HTTPS. HTTPS is required because browsers only allow microphone access from secure contexts.

## Quick start (Docker, recommended)

```bash
git clone https://github.com/wsyzzzf001/english-tutor.git
cd english-tutor
cp .env.example .env         # put your API key in XM_ARK_KEY
mkdir -p data
openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout data/key.pem -out data/cert.pem -days 3650 -subj "/CN=english-tutor"
docker compose up -d --build
```

Open `https://<server-ip>:8181` in a browser (accept the self-signed certificate warning the first time). The first visit shows a setup page where you pick the admin username and password; then add child accounts from the admin dashboard.

### Without Docker

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
sudo apt-get install ffmpeg           # macOS: brew install ffmpeg
export XM_BASE=$PWD XM_ARK_KEY=sk-...
mkdir -p data && openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout data/key.pem -out data/cert.pem -days 3650 -subj "/CN=english-tutor"
python app/server.py
```

## Configuration

All settings are environment variables; the admin dashboard can override the LLM URL / key / models and the child defaults at runtime (stored in the `global_settings` table — leave the API key field blank to keep the existing value).

| Variable | Default | Purpose |
| --- | --- | --- |
| `XM_ARK_KEY` | – | API key for the chat-completions endpoint (required) |
| `XM_ARK_URL` | Volcengine Ark plan endpoint | OpenAI-compatible `/chat/completions` URL |
| `XM_ARK_MODEL` | `deepseek-v4.1-flash-1214` | Teacher model |
| `XM_TRANS_MODEL` | `deepseek-v4.1-flash-economy` | Model used for Chinese captions |
| `ASR_MODEL` | `base` | faster-whisper model name or local path (`base`, `small`, …) |
| `XM_MODEL_DIR` | `/models` | faster-whisper download/cache dir |
| `XM_BASE` | `/base` | Data dir (`app.db`, `cert.pem`, `key.pem`) |
| `XM_FFMPEG` | `ffmpeg` | ffmpeg binary path |
| `XM_PORT` | `8181` | Public (HTTPS) port |
| `XM_INNER_PORT` | `18181` | Internal uvicorn port |

## Version

Current version: **v1.1.0**. The `VERSION` file at the repo root is the single source of truth — the backend reads it at startup and returns it from `GET /api/health` as `version`; the login and admin pages display it. Release notes live in [CHANGELOG.md](CHANGELOG.md); git tags follow `vX.Y.Z`.

## Security notes

- **Never commit `.env`, `data/`, `models/`, `*.db`, `*.pem`.** They are in `.gitignore`; keep it that way.
- The API key is stored either in the environment or (if you enter it in the admin dashboard) in SQLite in plain text — protect your server and its backups accordingly.
- Sessions are cookie-based (`xm_tok`, HttpOnly, Secure, SameSite=Lax). Passwords are PBKDF2-SHA256 with a per-account salt.
- This project is designed for a **LAN / personal server**. If you expose it to the internet, put it behind a real reverse proxy with a trusted certificate and add rate limiting.

## Project layout

```
app/server.py          FastAPI backend: auth, chat loop, ASR/LLM/TTS, admin APIs
app/static/index.html  Single-file front-end (kid page, login, admin dashboard)
docs/requirements-v4-zh.md   Original Chinese product spec
Dockerfile, docker-compose.yml, .env.example
```

## Contributing

Issues and pull requests are welcome. Please keep child-safety and privacy in mind: no telemetry, no child-identifying data in issues or test fixtures. Everything is MIT-licensed.
