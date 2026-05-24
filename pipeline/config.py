"""Central config: paths, models, dimensions, OpenRouter client."""
import os
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
ARTICLES_DIR = DATA_DIR / "articles"
DB_PATH = ROOT / "articles.db"

# Video output dimensions — vertical (Shorts/Reels-friendly)
VIDEO_W = 1080
VIDEO_H = 1920
VIDEO_FPS = 30

# Target video length budget in seconds
MIN_SECONDS = 30
MAX_SECONDS = 60
OPENER_SECONDS = 6  # 4-8s opener via Veo Lite

# Models
#
# Important: OpenRouter doesn't currently expose Seedream 4.5, gpt-4o-mini-tts,
# or Veo. Defaults below are the closest working substitutes on OpenRouter
# (verified 2026-05-24). Override via env vars if you want to try other IDs.
#
# Original spec → substitute used:
#   bytedance-seed/seedream-4.5           → google/gemini-3.1-flash-image-preview (Nano Banana 2)
#   openai/gpt-4o-mini-tts-2025-12-15     → openai/gpt-audio-mini
#   google/veo-3.1-lite                   → (no OpenRouter video gen — opener falls back to
#                                            a Ken-Burns animated still using the hook image)
MODEL_SCRIPT = os.getenv("MODEL_SCRIPT", "google/gemini-3.1-flash-lite")
MODEL_IMAGE = os.getenv("MODEL_IMAGE", "bytedance-seed/seedream-4.5")
MODEL_TTS = os.getenv("MODEL_TTS", "openai/gpt-4o-mini-tts-2025-12-15")
MODEL_VIDEO = os.getenv("MODEL_VIDEO", "")  # empty = use still-fallback for opener
# Article-body cleanup model (existing scraper)
MODEL_CLEANUP = os.getenv("OPENROUTER_MODEL", "google/gemini-3.1-flash-lite")

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")

# Direct OpenAI TTS (recommended for the `voice` stage).
# Why not OpenRouter? OpenAI's dedicated TTS models (gpt-4o-mini-tts, tts-1-hd)
# aren't proxied through OpenRouter — only the conversational gpt-audio* models
# are, and those tend to paraphrase or add filler. The direct TTS endpoint at
# /v1/audio/speech is a true text-to-speech engine: reads verbatim, returns mp3.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENAI_TTS_MODEL = os.getenv("OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
OPENAI_TTS_VOICE = os.getenv("OPENAI_TTS_VOICE", "alloy")
# Free-form instruction (gpt-4o-mini-tts and gpt-4o-tts only — ignored by tts-1*)
OPENAI_TTS_INSTRUCTIONS = os.getenv(
    "OPENAI_TTS_INSTRUCTIONS",
    "Speak in a confident, engaging science-journalist tone — present tense, "
    "slightly breathless, like a TikTok explainer. Read every word verbatim; "
    "do not add intros, summaries, or commentary."
)

# YouTube upload
def _flag(name: str, default: bool = False) -> bool:
    return os.getenv(name, "true" if default else "false").strip().lower() in ("1", "true", "yes", "on")


ALLOW_AUTOMATED_UPLOAD = _flag("ALLOW_AUTOMATED_UPLOAD", False)
# Auto-generate a custom YouTube thumbnail after `assemble`. Costs one image
# generation call (~$0.04 on Seedream). Disable to skip the image gen + PIL
# overlay step entirely — the upload will then fall back to YouTube's
# auto-picked frame. The `thumbnail` stage can still be run manually from the
# CLI or the web app even when this flag is off.
GENERATE_THUMBNAIL = _flag("GENERATE_THUMBNAIL", True)
YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID", "")
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "")
YOUTUBE_TOKEN_PATH = ROOT / ".youtube_token.json"      # gitignored
YOUTUBE_REDIRECT_URI = os.getenv(
    "YOUTUBE_REDIRECT_URI", "http://127.0.0.1:8000/auth/youtube/callback"
)
YOUTUBE_PRIVACY = os.getenv("YOUTUBE_PRIVACY", "public")  # private | unlisted | public

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def openrouter_client() -> OpenAI:
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY not set in .env")
    return OpenAI(api_key=OPENROUTER_API_KEY, base_url=OPENROUTER_BASE_URL)


def article_workdir(slug: str) -> Path:
    d = ARTICLES_DIR / slug
    (d / "images").mkdir(parents=True, exist_ok=True)
    (d / "audio").mkdir(parents=True, exist_ok=True)
    (d / "opener").mkdir(parents=True, exist_ok=True)
    return d


def slugify(url: str) -> str:
    """Turn an article URL into a stable folder slug."""
    from urllib.parse import urlparse
    path = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    slug = path.removesuffix(".html") or "article"
    # Keep filesystem-safe
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in slug)[:120]
