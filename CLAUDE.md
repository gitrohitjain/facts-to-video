# facts-to-video — implementation notes

This file is read into every Claude conversation; it's the orientation doc.
End-user docs (setup, usage examples) live in `README.md`.

## What this project is

A pipeline that turns a news article URL into a 30–60s vertical video (YouTube
Short / Reel / TikTok) and optionally uploads it as a YouTube Short. Two
operator surfaces:

- **CLI** — `run_pipeline.py` per-stage / per-article
- **Web app** — FastAPI + Jinja + HTMX + Tailwind (CDN), `webapp_main.py`

State lives in `articles.db` (SQLite). Generated media lives under
`data/articles/<slug>/`.

## Pipeline stages

Run in this order; each is idempotent and skips if its output exists. Per-stage
errors are captured into `pipeline_state.<stage>_error` and propagated to the UI.

| # | Stage | Module | Output |
|---|---|---|---|
| 1 | `fetch` | `pipeline/fetch.py` | `article.md`, `metadata.json`, `article_links` rows |
| 2 | `script` | `pipeline/script.py` | `script.json` (hook + 5–7 scenes) |
| 3 | `images` | `pipeline/images.py` | `images/01.png … 0N.png` |
| 4 | `voice` | `pipeline/voice.py` | `audio/voiceover.mp3`, `audio/captions.srt` |
| 5 | `opener` | `pipeline/opener.py` | `opener/opener.mp4` |
| 6 | `assemble` | `pipeline/assemble.py` | `final.mp4` (1080×1920 h264+aac) |
| 7 | `thumbnail` | `pipeline/thumbnail.py` | `thumbnail.jpg` (1080×1920 JPEG) |
| 8 | `upload` | `pipeline/youtube.py` | YouTube video + custom thumbnail |

`thumbnail` auto-appends after `assemble` if `GENERATE_THUMBNAIL=true` (default).
`upload` auto-appends after `assemble` if `ALLOW_AUTOMATED_UPLOAD=true`.

## Architecture map

```
run_pipeline.py            CLI orchestrator; uses _stage() context manager
                           for try/except + error column writes.
webapp_main.py             Uvicorn launcher.
webapp/
  app.py                   FastAPI routes. STAGE_NAMES + STAGE_COLS are the
                           source of truth for the stage list.
  jobs.py                  In-process background job manager.
                           Each Job has refresh_consumed: bool (HX-Refresh
                           dedup — see "Gotchas").
  templates/               Jinja + HTMX + Alpine. base.html = sidebar layout.
pipeline/
  config.py                All env reading. All other modules import from here.
  db.py                    SQLite schema + idempotent migrations
                           (_NEW_COLUMNS list — append new cols there).
  fetch.py                 httpx + trafilatura + LLM cleanup. Linkfilter
                           rejects nav/homepage URLs before recursive context
                           fetching.
  linkfilter.py            URL & anchor-text deny lists.
  script.py                Gemini Flash Lite → script.json. _unwrap() handles
                           common shape variants; one auto-retry with stricter
                           prompt at temperature=0.2.
  images.py                generate_image_to_path(prompt, out_path) is the
                           shared helper. Always uses modalities=["image"].
  voice.py                 Routing: OPENAI_API_KEY → OpenAI direct;
                           else OpenRouter /audio/speech;
                           else fall back to chat-completions PCM16 stream.
                           Captions built with faster-whisper word timestamps
                           on the actual audio (not script estimates).
  opener.py                Veo if MODEL_VIDEO set; else Ken-Burns ffmpeg
                           fallback on images/01.png.
  assemble.py              ffmpeg concat demuxer + subtitles filter.
                           NOTE: subtitle force_style values use ASS units
                           (384×288 canvas), not output pixels.
  thumbnail.py             Image gen + PIL text overlay + gradient.
  youtube.py               OAuth (PKCE state stored in _PENDING_PKCE dict),
                           videos.insert, thumbnails.set (with retry/backoff).
```

## DB schema (single source: `pipeline/db.py`)

- `articles` — discovery (URL, archive_year/month, published_date, discovered_at)
- `pipeline_state` — per-article workflow state. Each stage has the triple
  `<stage>_at`, `<output_path>`, `<stage>_error`. Plus `updated_at`,
  `last_failure_at`, `last_failed_stage` for "Recently failed" sort.
- `article_links` — every hyperlink in the source article + filter decision
  + summary (when used as context).

Migrations are idempotent: `_NEW_COLUMNS` lists `(table, col, type)` and
`_migrate()` calls `ALTER TABLE … ADD COLUMN` wrapped in try/except. Append to
that list when adding a new column.

## External APIs / models (verified 2026-05)

OpenRouter's `/v1/models` listing is **not authoritative** — some models work
when called directly even though they aren't in the catalog (Seedream 4.5,
gpt-4o-mini-tts-2025-12-15). Don't trust the listing alone; probe by calling.

| Need | Where | Endpoint | Notes |
|---|---|---|---|
| Script (LLM) | OpenRouter | `/chat/completions` | `google/gemini-3.1-flash-lite` is reliable + cheap |
| Body cleanup (LLM) | OpenRouter | `/chat/completions` | Configurable via `OPENROUTER_MODEL` |
| Images | OpenRouter | `/chat/completions` with `modalities: ["image"]` | Seedream 4.5 + Nano Banana 2 both work. **Don't** use `["image","text"]` — image-only models 404 |
| TTS | OpenRouter | `/audio/speech` | OpenAI-shape; `openai/gpt-4o-mini-tts-2025-12-15` works |
| TTS (alternate) | OpenAI direct | `/audio/speech` | If `OPENAI_API_KEY` set, used first |
| TTS (fallback) | OpenRouter | `/chat/completions` streaming PCM16 | Only for conversational gpt-audio* models |
| Video opener | none on OpenRouter | — | No video-output models exist there. Ken-Burns fallback. |
| Whisper (captions) | local | faster-whisper | tiny.en runs on CPU in seconds |
| YouTube | direct | Data API v3 | Requires verified channel for `thumbnails.set` |

## Gotchas / things we already learned the hard way

These are real bugs we've hit and fixed. Don't reintroduce them:

1. **Jinja `tojson` in HTML attributes** — outputs literal `"` characters. If
   the wrapping attribute uses `"`, the browser closes it mid-JSON. Always
   wrap `x-data='{{ … | tojson }}'` with **single quotes**.

2. **HTMX `HX-Refresh` loop** — sending `HX-Refresh: true` on every poll of a
   `done` job creates an infinite reload cycle. Use `Job.refresh_consumed` to
   send it exactly once. Code in `webapp/app.py:job_status`.

3. **Google OAuth PKCE** — `google-auth-oauthlib` autogenerates a
   `code_verifier` per Flow instance. The callback builds a *fresh* Flow, so
   the verifier is lost → "Missing code verifier". `pipeline/youtube.py`
   stores verifiers in `_PENDING_PKCE` keyed by OAuth `state`.

4. **YouTube `thumbnails.set` race** — fires too soon after `videos.insert`
   returns "video not found" sporadically. Retry with backoff
   `[1, 3, 7, 15]s`. Already in `set_custom_thumbnail`.

5. **YouTube Shorts feed hides custom thumbnails by design.** Setting works,
   but `/shorts/<id>` shows an auto-frame. Custom thumbnail IS visible on
   `/watch?v=<id>`, in search results, channel page, Studio. Not a bug.

6. **ffmpeg `subtitles` filter `force_style` uses ASS canvas units
   (384×288)**, not output pixels. `MarginV=520` pushes captions off-screen
   on a 1920px-tall frame. Current values: `FontSize=18, MarginV=90`.

7. **OpenRouter `gpt-audio*` is conversational**, not TTS. It paraphrases
   and adds preambles ("Sure!", "Absolutely…"). Use the dedicated
   `gpt-4o-mini-tts*` family via `/audio/speech` instead — see voice.py
   routing.

8. **`google/gemini-3.1-flash-lite` script output** sometimes wraps the
   schema in envelopes (`{"script": {...}}`) or uses aliases
   (`intro`/`segments`). `_unwrap()` in `pipeline/script.py` normalizes
   these; one auto-retry with explicit schema if it still fails.

9. **Scrapy 2.16 deprecated `start_requests`** — use `async def start()`.
   `archive_crawler.py` already uses the new form.

10. **LiveScience URL format change (May 2026)** — switched from legacy
    `/64655-purest-laser.html` to clean paths `/space/space-exploration/<slug>`.
    The archive parser must NOT filter on `.html` suffix.

## Environment

All env reading is centralized in `pipeline/config.py`. Other modules import
named constants from there. Don't read `os.getenv` elsewhere — keeps the
config surface auditable.

Flags use `_flag(name, default)` helper for consistent `true/1/yes/on` parsing.

## Web UI conventions

- All times shown in UTC+8 via the `local` Jinja filter (`webapp/app.py`).
- Media URLs include `?v=<mtime>` cache-busters so a freshly-regenerated file
  shows up after `HX-Refresh`.
- The active-job panel renders **server-side on first paint** when
  `?job=<id>` is in the URL — never a "Loading…" stall.
- Stage cards have 4 states: `pending`, `done`, `failed`, plus the live
  `running` state from the job poller. Failed stage = `<stage>_error` set
  AND `<stage>_at` null.

## Common edits

- **New env knob**: add to `pipeline/config.py`, surface in
  `webapp/app.py:page_settings`, document in `.env.example`.
- **New stage column**: add to `SCHEMA` in `pipeline/db.py`, append to
  `_NEW_COLUMNS` for migration, add to `STAGE_COLS` if it's a stage.
- **New stage**: add to `STAGES`/`STAGE_NAMES`/`STAGE_COLS`, write the
  module under `pipeline/`, wire dispatch in both `run_pipeline.py` and
  `webapp/app.py:action_run_pipeline.runner`, add empty-state UI in
  `article_detail.html`.
- **Tighten LLM JSON parsing**: extend `_HOOK_ALIASES` / `_SCENES_ALIASES`
  in `pipeline/script.py`, or improve `_unwrap()`.
