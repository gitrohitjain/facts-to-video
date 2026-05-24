"""End-to-end article → 30-60s vertical video pipeline.

Stages (idempotent — each skips if its output already exists):
  fetch    : article + linked-context → article.md + metadata.json
  script   : article.md → script.json (Gemini)
  images   : script.json → images/*.png (Seedream)
  voice    : script.json → audio/voiceover.mp3 + captions.srt (GPT-4o-mini-tts)
  opener   : script.json → opener/opener.mp4 (Veo Lite, 4-8s)
  assemble : all of the above → final.mp4 (ffmpeg)

Examples:
  uv run python run_pipeline.py --url https://www.livescience.com/64655-purest-laser.html
  uv run python run_pipeline.py --db-id 2
  uv run python run_pipeline.py --url ... --stages fetch,script
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from contextlib import contextmanager

from pipeline import config
from pipeline.db import get_conn, upsert_article, ensure_pipeline_row, update_state, now_utc


STAGE_ERROR_COLS = {
    "fetch": "fetch_error", "script": "script_error", "images": "images_error",
    "voice": "voice_error", "opener": "opener_error", "assemble": "assemble_error",
    "thumbnail": "thumbnail_error", "upload": "upload_error",
}


@contextmanager
def _stage(name: str, conn, article_id: int, swallow: bool = False):
    """Wrap a stage call: on failure, persist the stage error + failure tracking
    columns and re-raise (unless swallow=True, used for opener's soft fail)."""
    try:
        yield
    except Exception as e:
        update_state(
            conn, article_id,
            **{STAGE_ERROR_COLS[name]: str(e),
               "last_failure_at": now_utc(),
               "last_failed_stage": name},
        )
        if not swallow:
            raise
from pipeline.fetch import fetch_article
from pipeline.script import generate_script
from pipeline.images import generate_images
from pipeline.voice import synthesize_voice
from pipeline.opener import generate_opener
from pipeline.assemble import assemble
from pipeline.thumbnail import generate_thumbnail
from pipeline.youtube import upload_for_article

STAGES = ["fetch", "script", "images", "voice", "opener", "assemble", "thumbnail", "upload"]


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--url", help="Article URL")
    g.add_argument("--db-id", type=int, help="article_id from articles.db")
    ap.add_argument("--stages", default=",".join(STAGES),
                    help=f"comma-separated subset of: {','.join(STAGES)}")
    return ap.parse_args()


def main():
    args = parse_args()
    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    for s in stages:
        if s not in STAGES:
            sys.exit(f"Unknown stage: {s!r} (valid: {STAGES})")

    with get_conn() as conn:
        if args.url:
            url = args.url
            article_id = upsert_article(conn, url)
        else:
            row = conn.execute("SELECT id, url FROM articles WHERE id=?", (args.db_id,)).fetchone()
            if not row:
                sys.exit(f"No article with id={args.db_id}")
            article_id, url = row

        slug = config.slugify(url)
        workdir = config.article_workdir(slug)
        ensure_pipeline_row(conn, article_id, slug, workdir)
        print(f"\nArticle id={article_id}  slug={slug}\n  url: {url}\n  workdir: {workdir}\n")

        # FETCH
        if "fetch" in stages:
            print("── fetch ──────────────────────────────────────")
            with _stage("fetch", conn, article_id):
                fetch_article(url, conn, article_id)

        md_path = workdir / "article.md"
        if not md_path.exists():
            sys.exit("article.md missing — run with --stages fetch first")

        # SCRIPT
        if "script" in stages:
            print("\n── script ─────────────────────────────────────")
            with _stage("script", conn, article_id):
                generate_script(md_path, workdir, conn, article_id)

        script_path = workdir / "script.json"
        if not script_path.exists():
            sys.exit("script.json missing — run --stages script first")
        script = json.loads(script_path.read_text())

        # IMAGES
        if "images" in stages:
            print("\n── images ─────────────────────────────────────")
            with _stage("images", conn, article_id):
                generate_images(script, workdir, conn, article_id)

        # VOICE
        if "voice" in stages:
            print("\n── voice ──────────────────────────────────────")
            with _stage("voice", conn, article_id):
                synthesize_voice(script, workdir, conn, article_id)

        # OPENER (soft-fail: assemble can fall back without it)
        if "opener" in stages:
            print("\n── opener ─────────────────────────────────────")
            with _stage("opener", conn, article_id, swallow=True):
                generate_opener(script, workdir, conn, article_id)

        # ASSEMBLE
        if "assemble" in stages:
            print("\n── assemble ───────────────────────────────────")
            with _stage("assemble", conn, article_id):
                final = assemble(script, workdir, conn, article_id)
                print(f"\nassembled → {final}")

        # THUMBNAIL
        if "thumbnail" in stages:
            print("\n── thumbnail ──────────────────────────────────")
            with _stage("thumbnail", conn, article_id):
                generate_thumbnail(script, workdir, conn, article_id)

        # UPLOAD (explicit, or auto-triggered after assemble when flag is on)
        run_upload = "upload" in stages or (
            "assemble" in stages and config.ALLOW_AUTOMATED_UPLOAD
        )
        if run_upload:
            print("\n── upload ─────────────────────────────────────")
            with _stage("upload", conn, article_id):
                meta_path = workdir / "metadata.json"
                metadata = json.loads(meta_path.read_text()) if meta_path.exists() else {"url": url}
                video_id, watch_url = upload_for_article(workdir, metadata, conn, article_id)
                print(f"\nDONE → {watch_url}")


if __name__ == "__main__":
    main()
