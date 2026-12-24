# Changelog

Version numbers follow [Semantic Versioning](https://semver.org/). The single source of truth is the `VERSION` file at the repo root; the backend reads it at startup and returns it from `GET /api/health` (and the login / admin pages show it).

## v1.1.0 — 2026-12-24

Audio playback & turn-taking fixes.

- **Hand the turn back to the child.** After the teacher finishes speaking, the page now reliably switches to “tap 🎤 to keep talking” instead of sticking on “teacher speaking”.
- **More reliable playback.** Audio is played with WebAudio first (`AudioContext` + `decodeAudioData`), with a plain `<audio>` element as a fallback, a 30 s timeout, and a silent-WAV unlock on the first tap. A failed line is kept and can be replayed by tapping 🎤.
- **Failure visibility.** `playAudio()` returns `{ok, reason, b64}`; playback failures are reported to the new `POST /api/client_log` endpoint and logged server-side.
- **Barge-in.** Tapping 🎤 or 📷 while the teacher is speaking stops playback immediately and aborts the in-flight stream (generation counter + `AbortController`).
- **Backend streaming fix.** The SSE generator no longer cancels the translation task on normal completion (which could raise `CancelledError` and truncate the last sentence); translations now have a 10 s timeout, and `safe_tts` failures are logged.
- **Version number.** Added `VERSION`, `/api/health` now returns `version`, and the login / admin pages show it.

## v1.0.0 — 2026-12-22

Initial public release: self-hosted browser voice AI English tutor (FastAPI + faster-whisper + any OpenAI-compatible LLM + edge-tts), bilingual captions, per-child accounts and memory, parent/admin dashboard.
