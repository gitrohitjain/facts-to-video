# facts-to-video

Turn news/science articles into 30–60 second vertical videos (Shorts / Reels / TikTok format) using a chain of LLM, image-gen, TTS, and FFmpeg steps — all routed through [OpenRouter](https://openrouter.ai).

The pipeline:

```
URL → article.md (+ linked context) → script.json → 5–8 stills → narration mp3
                                                                       ↓
                                                 + Ken-Burns opener → final.mp4
                                                                       ↓
                                                       → YouTube Shorts upload
```

---

## 1. Prerequisites

- **Python 3.13** (or newer) and [`uv`](https://github.com/astral-sh/uv)
- **FFmpeg** on `$PATH` (`apt install ffmpeg` on Debian/Ubuntu)
- An **OpenRouter API key** (https://openrouter.ai/keys)
- For real narration audio: enable provider data sharing at
  [openrouter.ai/settings/privacy](https://openrouter.ai/settings/privacy)
  — OpenAI's audio models are gated behind a privacy opt-in.
- For YouTube Shorts uploads (optional): a Google Cloud project with the
  **YouTube Data API v3 enabled** and an OAuth 2.0 **Web application** client.
  See section 9 for the full Cloud Console walkthrough.

---

## 2. Setup

```bash
# Inside the repo root
uv sync                      # installs everything from pyproject.toml / uv.lock
cp .env.example .env         # then edit .env to add your key
```

`.env`:

```env
OPENROUTER_API_KEY=sk-or-v1-...

# Optional — override the model used at each stage
OPENROUTER_MODEL=openai/gpt-oss-20b                          # article body cleanup
MODEL_SCRIPT=google/gemini-3.1-flash-lite                    # video script writer
MODEL_IMAGE=google/gemini-3.1-flash-image-preview            # scene stills (Nano Banana 2)
MODEL_TTS=openai/gpt-audio-mini                              # narration
MODEL_VIDEO=                                                 # blank = use Ken-Burns fallback for opener

# YouTube Shorts upload (optional — only needed for the `upload` stage)
YOUTUBE_CLIENT_ID=...apps.googleusercontent.com
YOUTUBE_CLIENT_SECRET=GOCSPX-...
ALLOW_AUTOMATED_UPLOAD=false          # true → auto-upload after each `assemble`
YOUTUBE_PRIVACY=public                # private | unlisted | public
YOUTUBE_REDIRECT_URI=http://127.0.0.1:8000/auth/youtube/callback
```

### About the model defaults

The original spec called for `bytedance-seed/seedream-4.5` (images),
`openai/gpt-4o-mini-tts-2025-12-15` (TTS), and `google/veo-3.1-lite` (video).
**None of those are currently available on OpenRouter** (verified 2026-05-24).
Defaults above use the closest live substitutes:

| Stage | Spec | Substitute |
|---|---|---|
| Script | `google/gemini-3.1-flash-lite` | same — available ✅ |
| Image | `bytedance-seed/seedream-4.5` | `google/gemini-3.1-flash-image-preview` |
| TTS   | `openai/gpt-4o-mini-tts-...` | `openai/gpt-audio-mini` |
| Video opener | `google/veo-3.1-lite` | Ken-Burns animation on the first scene still (no OpenRouter video models exist) |

Change any of them in `.env`. If/when an OpenRouter video model lands, set
`MODEL_VIDEO=…` and the opener stage will use it automatically.

---

## 3. Workflows

There are three workflows in this repo. They share `articles.db` and the
OpenRouter client.

### A) Discover article URLs from monthly archives

```bash
uv run python archive_crawler.py --start 2019-01 --end 2019-03
# or interactive: just `uv run python archive_crawler.py` and answer prompts
```

Crawls `https://www.livescience.com/archive/{YYYY}/{MM}` and stores every
discovered article into `articles.db` (table: `articles`) with tracking
columns (`status`, `discovered_at`, `published_date`, etc.). Idempotent —
re-running the same range inserts nothing new.

### B) Single-article scrape (early scripts, no video)

```bash
uv run python scrape_article.py            # LLM-cleaned body  → article.json
uv run python scrape_article_non_llm.py    # trafilatura body  → article_non_llm.json
```

These were the prototype scrapers; the full pipeline (workflow C) supersedes them
but they're handy for debugging the cleanup quality on a single URL.

### C) Web app (recommended)

```bash
uv run python webapp_main.py            # http://127.0.0.1:8000
uv run python webapp_main.py --port 8080 --reload
```

Pages:
- **`/`** Dashboard — counts, recent activity, quick "new from URL"
- **`/crawl`** — kick off monthly-archive crawls, see live logs
- **`/articles`** — sortable / filterable / searchable table of every discovered article with per-stage status pills (7 stages: F·S·I·V·O·A·U)
- **`/articles/<id>`** — per-article workspace: live stage grid, "Run pipeline" with stage checkboxes, tabs for Final Video / Script / Images (regenerate each) / Audio + Captions / Opener / Markdown / Links. The Final Video tab has an **Upload to YouTube** button (or shows the watch URL once uploaded).
- **`/settings`** — view configured models, ping OpenRouter, Connect/Disconnect YouTube
- **`/auth/youtube`** + **`/auth/youtube/callback`** — OAuth 2.0 flow

Long-running stages (image gen, upload, crawl, etc.) run in a background
thread pool; the UI polls for status via HTMX every 2-3s and tails the
captured stdout. When a job finishes, the polled partial returns
`HX-Refresh: true` so the page reloads with cache-busted media URLs
(`?v=<mtime>`), showing the freshly written video / images / audio. All
timestamps in the UI are displayed in **UTC+8**.

### D) Full article → video pipeline (CLI)

```bash
# By URL (auto-inserts into articles.db if new)
uv run python run_pipeline.py --url https://www.livescience.com/64655-purest-laser.html

# Or by an existing row in articles.db
uv run python run_pipeline.py --db-id 2

# Run only specific stages (idempotent — outputs are reused if present)
uv run python run_pipeline.py --db-id 2 --stages fetch,script
uv run python run_pipeline.py --db-id 2 --stages images
uv run python run_pipeline.py --db-id 2 --stages voice,assemble
```

Stage list (run in this order):

1. **`fetch`** — scrape article, LLM-clean the body, fetch linked context
   articles (filtered for nav / homepage junk via `pipeline/linkfilter.py`),
   summarize each, write `article.md` + `metadata.json`.
2. **`script`** — feed `article.md` to the script-writer LLM; produce
   `script.json` with a hook + 5–7 scenes (each with narration, image prompt,
   on-screen caption, duration).
3. **`images`** — generate one vertical 9:16 PNG per scene
   (`images/01.png` … `0N.png`). The image stage skips PNGs that already
   exist, so deleting a single image and re-running regenerates only that one.
4. **`voice`** — synthesize the full narration via streamed PCM16, transcode
   to MP3 (`audio/voiceover.mp3`), and build a **word-chunked SRT**
   (`audio/captions.srt`) distributed across the *actual* audio duration so
   every spoken word appears on screen in ~3-word bursts (Reels-style).
5. **`opener`** — Veo-Lite hook (or, by default, a Ken-Burns ffmpeg animation
   on `images/01.png`) → `opener/opener.mp4`.
6. **`assemble`** — FFmpeg concat: opener + per-scene Ken-Burns clips, mux
   narration audio, burn captions with a bold-white + black-outline style →
   `final.mp4`.
7. **`upload`** — push `final.mp4` to YouTube as a Short via the Data API v3.
   Runs only when explicitly requested with `--stages upload`, when the
   **Upload to YouTube** button in the web app is pressed, or automatically
   after `assemble` if `ALLOW_AUTOMATED_UPLOAD=true`.

---

## 4. File layout

```
facts-to-video/
├── README.md
├── CLAUDE.md                  # quick-reference for the LLM-cleanup scraper
├── pyproject.toml / uv.lock
├── .env / .env.example
│
├── articles.db                # sqlite — see schema below
├── .youtube_token.json        # OAuth token (gitignored, written after Connect YouTube)
│
├── scrape_article.py          # single-URL scrape, LLM-cleaned body
├── scrape_article_non_llm.py  # single-URL scrape, trafilatura
├── archive_crawler.py         # monthly-archive crawler → articles.db
├── run_pipeline.py            # orchestrator for the full video pipeline
├── webapp_main.py             # launcher for the web app
│
├── pipeline/
│   ├── config.py     # paths, models, OpenRouter + YouTube settings, dimensions
│   ├── db.py         # sqlite schema + helpers (articles, pipeline_state, article_links)
│   ├── linkfilter.py # decide which scraped hyperlinks are kept as context
│   ├── fetch.py      # article + linked-context → article.md
│   ├── script.py     # Gemini → script.json
│   ├── images.py     # image-gen via chat-completions modalities
│   ├── voice.py      # streamed PCM16 TTS + word-chunked SRT
│   ├── opener.py     # Veo or Ken-Burns fallback
│   ├── assemble.py   # FFmpeg Ken-Burns + concat + mux + burned subs
│   └── youtube.py    # OAuth flow + videos.insert resumable upload
│
├── webapp/
│   ├── app.py        # FastAPI routes (pages, actions, OAuth callbacks)
│   ├── jobs.py       # in-process background-job manager
│   └── templates/    # Jinja2 + HTMX + Tailwind (via CDN) + Alpine.js
│
└── data/articles/<slug>/      # one folder per article
    ├── article.md             # main body + "Background context" sections
    ├── metadata.json          # title, url, kept_links, ...
    ├── script.json            # hook + scenes (timings, prompts, captions)
    ├── script_raw.json        # raw LLM output (debugging)
    ├── images/01.png ... 0N.png
    ├── audio/voiceover.mp3
    ├── audio/captions.srt
    ├── opener/opener.mp4
    └── final.mp4              # 1080x1920 vertical, h264+aac
```

---

## 5. Database

`articles.db` is the single source of truth for both discovery and pipeline state.

### `articles`
Discovered article URLs (from `archive_crawler.py` or `run_pipeline.py --url`).
Columns: `id`, `url` (UNIQUE), `title`, `published_date`, `archive_year`,
`archive_month`, `source_archive_url`, `discovered_at`, `status`, `scraped_at`,
`retry_count`, `last_error`.

### `pipeline_state`
One row per article currently being videoed. For each stage we store a
completion timestamp, the output path, and `*_error` if anything failed.
Columns: `article_id`, `slug`, `workdir`, then per-stage triples
(`fetched_at` / `markdown_path` / `fetch_error`, …, plus
`uploaded_at` / `youtube_video_id` / `youtube_url` / `upload_error` for the
upload stage). New columns are added via idempotent `ALTER TABLE` so existing
databases migrate automatically on startup.

### `article_links`
Per-article record of every hyperlink in the source article: whether it was
kept as background context, the filter reason if dropped, and the LLM/trafilatura
summary if fetched.

### Useful queries

```bash
# Discovery progress
sqlite3 articles.db "SELECT archive_year, archive_month, COUNT(*) FROM articles GROUP BY 1,2;"

# Pipeline status board
sqlite3 -header -column articles.db "
  SELECT slug, fetched_at IS NOT NULL fetch, scripted_at IS NOT NULL script,
         image_count, voiced_at IS NOT NULL voice, opener_at IS NOT NULL opener,
         assembled_at IS NOT NULL done, youtube_url
  FROM pipeline_state;"

# Which links were dropped and why
sqlite3 -header -column articles.db "SELECT url, anchor_text, filter_reason
  FROM article_links WHERE is_used = 0;"
```

---

## 6. Common tasks

### Re-render only the final video (after editing captions / images by hand)

```bash
uv run python run_pipeline.py --db-id 2 --stages assemble
```

### Regenerate a single image you didn't like

Delete `data/articles/<slug>/images/03.png` and re-run `--stages images,assemble`.
The image stage skips PNGs that already exist.

### Force a complete rebuild

```bash
rm -rf data/articles/<slug>
uv run python run_pipeline.py --db-id 2
```

### Process a backlog from the archive crawler

```bash
# Build the discovery list
uv run python archive_crawler.py --start 2019-01 --end 2019-01

# Pick the next pending one (or write a small loop)
sqlite3 articles.db "SELECT id FROM articles
  WHERE status='pending' AND id NOT IN (SELECT article_id FROM pipeline_state)
  LIMIT 1;"

uv run python run_pipeline.py --db-id <id>
```

### Upload an already-assembled video to YouTube

```bash
# CLI
uv run python run_pipeline.py --db-id 2 --stages upload

# Or click "Upload to YouTube" on /articles/2 in the web app
```

The first time, you'll need to **Connect YouTube** from Settings (or visit
`/auth/youtube`). The token is cached in `.youtube_token.json` and reused
silently after that, with automatic refresh.

---

## 7. Troubleshooting

### OpenRouter

**`No endpoints available matching your guardrail restrictions and data policy`**
The audio (or other gated) model isn't accessible until you toggle data sharing
at <https://openrouter.ai/settings/privacy>. One click, then re-run the stage.
This was the first error hit during the `voice` stage.

**Voice stage returns `400 Audio output requires stream: true` / `Unsupported value: 'audio.format' does not support 'mp3' when stream=true`**
OpenRouter routes audio models (`openai/gpt-audio*`) through the chat
completions endpoint with two non-obvious requirements: `stream: true` is
mandatory, and the only supported `audio.format` while streaming is `pcm16`.
`pipeline/voice.py` handles both — it streams base64 PCM16 chunks, wraps them
in a 24 kHz mono WAV, and transcodes to MP3 with ffmpeg.

**Voice stage produces a silent placeholder**
You probably ran a stub generator before the privacy toggle was enabled.
Verify with `ffprobe audio/voiceover.mp3` — a real narration is ~150–300 KB
for ~30 s; ~140 KB at 35 s is the silent placeholder. Re-run
`--stages voice,assemble`.

**`Model X does not exist` from OpenRouter**
The model ID may have been renamed or removed. List what's live:
```bash
uv run python -c "
import httpx, os; from dotenv import load_dotenv; load_dotenv()
r = httpx.get('https://openrouter.ai/api/v1/models',
              headers={'Authorization': f'Bearer {os.getenv(\"OPENROUTER_API_KEY\")}'})
for m in r.json()['data'][:50]: print(m['id'])
"
```
Then set the relevant `MODEL_*` env var in `.env`. Notably, three IDs from
the original spec aren't on OpenRouter at all (Seedream 4.5, gpt-4o-mini-tts,
veo-3.1-lite) — see the substitute table in §2.

### Script & FFmpeg

**Script generation fails JSON parse**
The raw LLM output is saved to `data/articles/<slug>/script_raw.txt` for
inspection. The validator also normalizes common variants (e.g. Gemini
sometimes puts `narration` on the hook instead of `text`, or `image_prompt`
instead of `video_prompt`) — see `pipeline/script.py:_normalize_and_validate`.

**Captions don't appear on the final video**
The most common cause: oversized `MarginV` in the `force_style` string. The
ffmpeg `subtitles` filter renders SRT internally as ASS with a 384×288
canvas, so `FontSize`, `MarginV`, etc. are in those *small* units, not output
pixels. A `MarginV=520` pushes the line above the top of frame. The defaults
in `pipeline/assemble.py` (`FontSize=18, MarginV=90`) sit roughly 1/3 from
the bottom of a 1080×1920 output.

**FFmpeg subtitle filter chokes on `:` in paths**
Already handled in `pipeline/assemble.py` (`:` and `'` are escaped). If you
move the workdir to a path with unusual characters, watch this filter call.

### YouTube upload

**`invalid_grant: Missing code verifier`** on the OAuth callback
Google requires PKCE for Web OAuth clients. `google-auth-oauthlib`
auto-generates a `code_verifier` on the authorization request, but the
callback handler builds a fresh `Flow` so the verifier is lost.
`pipeline/youtube.py` stashes each verifier in a module-level dict keyed by
the OAuth `state` and replays it during `complete_auth(code, state=…)`.
Don't restart the web app between clicking *Connect YouTube* and the
redirect-back — the in-memory dict is lost on restart and you'll need to
start the OAuth dance over.

**`YouTube Data API v3 has not been used in project … or it is disabled`**
You created OAuth credentials but didn't enable the API itself. Visit
<https://console.developers.google.com/apis/api/youtube.googleapis.com/overview>,
make sure the right project is selected, click **Enable**, wait ~30–60 s
for propagation, then retry. The token from your already-completed Connect
step is still valid — no re-auth needed.

**`redirect_uri_mismatch`**
The redirect URI configured in Google Cloud Console must *exactly* match
`YOUTUBE_REDIRECT_URI` in `.env`, including scheme, host, port, and path.
The default is `http://127.0.0.1:8000/auth/youtube/callback` — use `127.0.0.1`,
not `localhost`. If you run the web app on a different port, update both
sides.

**Upload `403 quotaExceeded`**
Default daily quota is 10,000 units. A single upload costs ~1,600 → max
~6 uploads/day on the free tier. Request a quota increase in the Cloud
Console or wait until 00:00 Pacific Time for the daily reset.

---

## 8. Costs (rough order of magnitude)

Per 45-second video, assuming current OpenRouter pricing:

| Stage | Provider | ~Cost |
|---|---|---|
| body cleanup | openai/gpt-oss-20b | < $0.001 |
| script | google/gemini-3.1-flash-lite | < $0.001 |
| 5–7 images | Nano Banana 2 | $0.04–0.08 |
| TTS (~600 chars) | openai/gpt-audio-mini | ~$0.01–0.02 |
| opener | Ken-Burns fallback (free) | $0 |
| YouTube upload | YouTube Data API v3 | free (uses 1,600 / 10,000 daily quota units) |
| **Total per video** | | **~$0.05–0.10** |

Bulk processing the entire archive of a publication is well within hobby-budget
range if you avoid the more expensive image models. The YouTube quota is the
binding constraint at scale (~6 uploads/day per Cloud project on the free tier).

---

## 9. YouTube Shorts setup (one-time)

Skip this section if you don't need automated uploads. Otherwise:

1. **Create / pick a Google Cloud project** at
   <https://console.cloud.google.com/projectcreate>.
2. **Enable the YouTube Data API v3** — go to *APIs & Services → Library*,
   search "YouTube Data API v3", click **Enable**. (Easy to forget; see
   troubleshooting if you only do steps 3–4 first.)
3. **Configure the OAuth consent screen** — *APIs & Services → OAuth consent
   screen*. User type: External. Add the scope
   `https://www.googleapis.com/auth/youtube.upload`. While the app is in
   "Testing" mode, add your own Google account under "Test users".
4. **Create OAuth credentials** — *APIs & Services → Credentials → Create
   Credentials → OAuth client ID*. Application type: **Web application**.
   Under "Authorized redirect URIs", add:
   ```
   http://127.0.0.1:8000/auth/youtube/callback
   ```
   (Use `127.0.0.1`, not `localhost`. If you run the web app on a different
   port, change both this URI and `YOUTUBE_REDIRECT_URI` in `.env`.)
5. **Copy the client ID + secret** into `.env`:
   ```env
   YOUTUBE_CLIENT_ID=…apps.googleusercontent.com
   YOUTUBE_CLIENT_SECRET=GOCSPX-…
   ALLOW_AUTOMATED_UPLOAD=false      # set to true once you're confident
   YOUTUBE_PRIVACY=public            # private | unlisted | public
   ```
6. **Connect once** — start the web app (`uv run python webapp_main.py`),
   open `/settings`, click **Connect YouTube**, grant the upload scope.
   The token is saved to `.youtube_token.json` (gitignored) and reused
   automatically thereafter, refreshing itself when expired.

After that, uploading is one click in the UI or `--stages upload` from the CLI.

### Behaviour of the `ALLOW_AUTOMATED_UPLOAD` flag

| Value | What happens after `assemble` |
|---|---|
| `false` (default) | Nothing. The "Upload to YouTube" button shows on the article page; nothing is uploaded until you click it (or run `--stages upload`). |
| `true` | The orchestrator automatically appends an `upload` stage. Auto-upload happens both in the CLI and in the web app's "Run pipeline" form. |

The flag is read once at process start from `.env`; restart the web app after
changing it.
