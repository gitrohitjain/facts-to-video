"""FastAPI web app for the facts-to-video pipeline."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

LOCAL_TZ = timezone(timedelta(hours=8))  # UTC+8 (Singapore / Hong Kong / Beijing)

from pipeline import config
from pipeline.db import (
    init_db, ensure_pipeline_row, get_state, update_state, upsert_article,
)
from pipeline.fetch import fetch_article
from pipeline.script import generate_script
from pipeline.images import generate_images, _generate_one as _gen_one_image
from pipeline.voice import synthesize_voice
from pipeline.opener import generate_opener
from pipeline.assemble import assemble
from pipeline.thumbnail import generate_thumbnail
from pipeline import youtube as yt_mod
from pipeline.youtube import upload_for_article, authorization_url, complete_auth, is_authenticated

from .jobs import submit, JOBS, Job

ROOT = config.ROOT
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _read_file_filter(path: str | None) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8")
    except Exception:
        return ""


def _local_filter(iso_str: str | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Convert a stored UTC ISO timestamp to UTC+8 and format. Tolerant of None / partial inputs."""
    if not iso_str:
        return ""
    s = iso_str.rstrip("Z")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return iso_str
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ).strftime(fmt)


TEMPLATES.env.filters["read_file"] = _read_file_filter
TEMPLATES.env.filters["local"] = _local_filter

app = FastAPI(title="facts-to-video")
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.mount("/data", StaticFiles(directory=str(ROOT / "data")), name="data")


# ────────────────────────── helpers ──────────────────────────

def db():
    """Return a fresh sqlite connection (each request gets one)."""
    conn = init_db(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _slug_to_workdir(slug: str) -> Path:
    return config.ARTICLES_DIR / slug


STAGE_NAMES = ("fetch", "script", "images", "voice", "opener", "assemble", "thumbnail", "upload")

# Maps each stage to (timestamp column, error column) on pipeline_state.
STAGE_COLS: dict[str, tuple[str, str]] = {
    "fetch":     ("fetched_at",    "fetch_error"),
    "script":    ("scripted_at",   "script_error"),
    "images":    ("images_at",     "images_error"),
    "voice":     ("voiced_at",     "voice_error"),
    "opener":    ("opener_at",     "opener_error"),
    "assemble":  ("assembled_at",  "assemble_error"),
    "thumbnail": ("thumbnail_at",  "thumbnail_error"),
    "upload":    ("uploaded_at",   "upload_error"),
}


def _stage_status(state: dict | None) -> dict[str, dict]:
    """Map each pipeline stage to its status badge data.

    States: pending | done | failed. (running is set live by the job panel,
    not here.) `failed` means we have an error but no completion timestamp,
    i.e. the last attempt for this stage didn't succeed.
    """
    if not state:
        return {s: {"status": "pending", "ts": None, "err": None} for s in STAGE_NAMES}
    out: dict[str, dict] = {}
    for stage, (ts_col, err_col) in STAGE_COLS.items():
        ts = state.get(ts_col)
        err = state.get(err_col)
        if ts:
            status = "done"
            err = None  # hide stale errors once the stage completes
        elif err:
            status = "failed"
        else:
            status = "pending"
        entry = {"status": status, "ts": ts, "err": err}
        if stage == "images":
            entry["count"] = state.get("image_count") or 0
        out[stage] = entry
    return out


def _summary_counts() -> dict[str, int]:
    conn = db()
    total = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM articles WHERE status='pending'").fetchone()[0]
    in_pipeline = conn.execute("SELECT COUNT(*) FROM pipeline_state").fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM pipeline_state WHERE assembled_at IS NOT NULL").fetchone()[0]
    conn.close()
    return {"total": total, "pending": pending, "in_pipeline": in_pipeline, "done": done}


# ────────────────────────── pages ──────────────────────────

@app.get("/", response_class=HTMLResponse)
def page_dashboard(request: Request):
    conn = db()
    counts = _summary_counts()
    recent_articles = conn.execute("""
        SELECT a.id, a.url, a.title, a.published_date,
               ps.assembled_at, ps.images_at, ps.scripted_at, ps.fetched_at, ps.slug
        FROM articles a
        LEFT JOIN pipeline_state ps ON ps.article_id = a.id
        ORDER BY COALESCE(ps.updated_at, a.discovered_at) DESC
        LIMIT 10
    """).fetchall()
    conn.close()
    recent_jobs = JOBS.all(limit=8)
    return TEMPLATES.TemplateResponse(request, "dashboard.html", {
        "counts": counts,
        "recent_articles": recent_articles, "recent_jobs": recent_jobs,
        "active_nav": "dashboard",
    })


SORT_OPTIONS: dict[str, tuple[str, str]] = {
    # key → (display label, ORDER BY clause). NULLS LAST keeps un-touched rows
    # from squatting at the top when sorting by a pipeline timestamp.
    "activity":   ("Last activity",        "ps.updated_at DESC NULLS LAST, a.discovered_at DESC"),
    "uploaded":   ("Recently uploaded",    "ps.uploaded_at DESC NULLS LAST"),
    "assembled":  ("Recently assembled",   "ps.assembled_at DESC NULLS LAST"),
    "failed":     ("Recently failed",      "ps.last_failure_at DESC NULLS LAST"),
    "published_desc": ("Published (newest)", "a.published_date DESC NULLS LAST"),
    "published_asc":  ("Published (oldest)", "a.published_date ASC  NULLS LAST"),
    "discovered": ("Recently discovered",  "a.discovered_at DESC"),
    "title":      ("Title (A→Z)",          "a.title COLLATE NOCASE ASC"),
}
DEFAULT_SORT = "activity"


@app.get("/articles", response_class=HTMLResponse)
def page_articles(request: Request, status: str = "all", q: str = "",
                  sort: str = DEFAULT_SORT):
    if sort not in SORT_OPTIONS:
        sort = DEFAULT_SORT
    conn = db()
    where = []
    params: list[Any] = []
    if status == "done":
        where.append("ps.assembled_at IS NOT NULL")
    elif status == "in_progress":
        where.append("ps.article_id IS NOT NULL AND ps.assembled_at IS NULL")
    elif status == "untouched":
        where.append("ps.article_id IS NULL")
    elif status == "failed":
        where.append("ps.last_failure_at IS NOT NULL AND ps.assembled_at IS NULL")
    elif status == "uploaded":
        where.append("ps.uploaded_at IS NOT NULL")
    if q:
        where.append("(a.title LIKE ? OR a.url LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    order_clause = SORT_OPTIONS[sort][1]
    rows = conn.execute(f"""
        SELECT a.id, a.url, a.title, a.published_date, a.archive_year, a.archive_month,
               a.discovered_at,
               ps.slug, ps.fetched_at, ps.scripted_at, ps.images_at,
               ps.voiced_at, ps.opener_at, ps.assembled_at, ps.thumbnail_at,
               ps.uploaded_at, ps.youtube_url,
               ps.last_failure_at, ps.last_failed_stage,
               ps.updated_at, ps.image_count
        FROM articles a
        LEFT JOIN pipeline_state ps ON ps.article_id = a.id
        {where_sql}
        ORDER BY {order_clause}
        LIMIT 200
    """, params).fetchall()
    conn.close()
    return TEMPLATES.TemplateResponse(request, "articles.html", {
        "rows": rows, "status": status, "q": q, "sort": sort,
        "sort_options": [(k, v[0]) for k, v in SORT_OPTIONS.items()],
        "active_nav": "articles",
    })


@app.get("/articles/{article_id}", response_class=HTMLResponse)
def page_article_detail(request: Request, article_id: int):
    conn = db()
    art = conn.execute("SELECT * FROM articles WHERE id=?", (article_id,)).fetchone()
    if not art:
        raise HTTPException(404, "article not found")
    state = get_state(conn, article_id)
    links = conn.execute(
        "SELECT url, anchor_text, is_used, filter_reason, summary "
        "FROM article_links WHERE article_id=? ORDER BY is_used DESC, anchor_text",
        (article_id,)
    ).fetchall()
    conn.close()

    stages = _stage_status(state)
    slug = state.get("slug") if state else None
    workdir = _slug_to_workdir(slug) if slug else None

    # Load resources for tabs
    md_text = ""
    if state and state.get("markdown_path") and Path(state["markdown_path"]).exists():
        md_text = Path(state["markdown_path"]).read_text(encoding="utf-8")

    script_json: dict | None = None
    if state and state.get("script_path") and Path(state["script_path"]).exists():
        script_json = json.loads(Path(state["script_path"]).read_text(encoding="utf-8"))

    images: list[str] = []
    if workdir and (workdir / "images").exists():
        images = sorted(p.name for p in (workdir / "images").glob("*.png"))

    has_audio = bool(workdir and (workdir / "audio" / "voiceover.mp3").exists())
    has_opener = bool(workdir and (workdir / "opener" / "opener.mp4").exists())
    has_final = bool(workdir and (workdir / "final.mp4").exists())

    # Cache-bust media URLs with file mtime so a freshly-generated final.mp4
    # actually loads instead of the browser-cached old one.
    def _v(rel: str) -> int:
        if not workdir:
            return 0
        p = workdir / rel
        return int(p.stat().st_mtime) if p.exists() else 0

    versions = {
        "final":     _v("final.mp4"),
        "opener":    _v("opener/opener.mp4"),
        "audio":     _v("audio/voiceover.mp3"),
        "thumbnail": _v("thumbnail.jpg"),
    }
    image_versions = {img: _v(f"images/{img}") for img in images}
    has_thumbnail = bool(workdir and (workdir / "thumbnail.jpg").exists())

    jobs = JOBS.for_article(article_id)[:8]

    missing_stages = [s for s in STAGE_NAMES if stages[s]["status"] != "done"]
    failed_stages = [s for s, v in stages.items() if v["status"] == "failed"]

    return TEMPLATES.TemplateResponse(request, "article_detail.html", {
        "article": art, "state": state, "stages": stages,
        "missing_stages": missing_stages, "failed_stages": failed_stages,
        "all_stages": list(STAGE_NAMES),
        "slug": slug, "md_text": md_text, "script_json": script_json,
        "images": images, "image_versions": image_versions,
        "versions": versions,
        "has_audio": has_audio, "has_opener": has_opener,
        "has_final": has_final, "has_thumbnail": has_thumbnail,
        "links": links, "jobs": jobs,
        "yt_connected": is_authenticated(),
        "yt_auto": config.ALLOW_AUTOMATED_UPLOAD,
        "generate_thumbnail": config.GENERATE_THUMBNAIL,
        "active_nav": "articles",
    })


@app.get("/crawl", response_class=HTMLResponse)
def page_crawl(request: Request, job: str = ""):
    active_job = JOBS.get(job) if job else None
    return TEMPLATES.TemplateResponse(request, "crawl.html", {
        "active_nav": "crawl",
        "recent_jobs": [j for j in JOBS.all(20) if j.kind == "crawl"],
        "active_job": active_job,
    })


@app.get("/settings", response_class=HTMLResponse)
def page_settings(request: Request):
    return TEMPLATES.TemplateResponse(request, "settings.html", {
        "active_nav": "settings",
        "models": {
            "MODEL_CLEANUP": config.MODEL_CLEANUP,
            "MODEL_SCRIPT": config.MODEL_SCRIPT,
            "MODEL_IMAGE": config.MODEL_IMAGE,
            "MODEL_TTS": config.MODEL_TTS,
            "MODEL_VIDEO": config.MODEL_VIDEO or "(fallback to Ken-Burns still)",
        },
        "api_key_configured": bool(config.OPENROUTER_API_KEY),
        "dimensions": f"{config.VIDEO_W}x{config.VIDEO_H} @ {config.VIDEO_FPS}fps",
        "duration_budget": f"{config.MIN_SECONDS}–{config.MAX_SECONDS}s",
        "yt_connected": is_authenticated(),
        "yt_client_configured": bool(config.YOUTUBE_CLIENT_ID and config.YOUTUBE_CLIENT_SECRET),
        "yt_auto": config.ALLOW_AUTOMATED_UPLOAD,
        "yt_privacy": config.YOUTUBE_PRIVACY,
        "yt_redirect_uri": config.YOUTUBE_REDIRECT_URI,
        "generate_thumbnail": config.GENERATE_THUMBNAIL,
    })


# ────────────────────────── actions (POST) ──────────────────────────

@app.post("/articles/new")
def action_new_article(url: str = Form(...)):
    conn = db()
    article_id = upsert_article(conn, url)
    slug = config.slugify(url)
    workdir = config.article_workdir(slug)
    ensure_pipeline_row(conn, article_id, slug, workdir)
    conn.close()
    return RedirectResponse(f"/articles/{article_id}", status_code=303)


@app.post("/articles/{article_id}/run")
def action_run_pipeline(article_id: int, stages: str = Form(...)):
    selected = [s.strip() for s in stages.split(",") if s.strip()]
    valid = set(STAGE_NAMES)
    selected = [s for s in selected if s in valid]
    if not selected:
        raise HTTPException(400, "no valid stages")

    conn = db()
    art = conn.execute("SELECT id, url FROM articles WHERE id=?", (article_id,)).fetchone()
    if not art:
        conn.close()
        raise HTTPException(404, "article not found")
    url = art["url"]
    slug = config.slugify(url)
    workdir = config.article_workdir(slug)
    ensure_pipeline_row(conn, article_id, slug, workdir)
    conn.close()

    # Auto-append thumbnail after assemble when GENERATE_THUMBNAIL=true
    # (still runnable manually via the checkbox when the flag is off)
    if config.GENERATE_THUMBNAIL and "assemble" in selected and "thumbnail" not in selected:
        selected.append("thumbnail")
    # Auto-append upload after assemble when the flag is on
    if config.ALLOW_AUTOMATED_UPLOAD and "assemble" in selected and "upload" not in selected:
        selected.append("upload")

    def runner(job: Job):
        c = init_db(config.DB_PATH)
        completed: list[str] = []
        try:
            for stage in selected:
                print(f"── {stage} ──────────────────────────────")
                try:
                    if stage == "fetch":
                        fetch_article(url, c, article_id)
                    elif stage == "script":
                        md_path = workdir / "article.md"
                        if not md_path.exists():
                            raise RuntimeError("article.md missing — run fetch first")
                        generate_script(md_path, workdir, c, article_id)
                    elif stage == "upload":
                        meta_path = workdir / "metadata.json"
                        metadata = json.loads(meta_path.read_text()) if meta_path.exists() else {"url": url}
                        upload_for_article(workdir, metadata, c, article_id)
                    else:
                        sp = workdir / "script.json"
                        if not sp.exists():
                            raise RuntimeError("script.json missing — run script first")
                        script = json.loads(sp.read_text())
                        if stage == "images":
                            generate_images(script, workdir, c, article_id)
                        elif stage == "voice":
                            synthesize_voice(script, workdir, c, article_id)
                        elif stage == "opener":
                            generate_opener(script, workdir, c, article_id)
                        elif stage == "assemble":
                            assemble(script, workdir, c, article_id)
                        elif stage == "thumbnail":
                            generate_thumbnail(script, workdir, c, article_id)
                    completed.append(stage)
                except Exception as e:
                    # Persist the stage-specific error and re-raise so the
                    # loop aborts — subsequent stages (including `upload`)
                    # don't run after a failure. Also stamp last_failure_at /
                    # last_failed_stage so the Articles list can sort by
                    # "Recently failed".
                    err_col = STAGE_COLS[stage][1]
                    from pipeline.db import now_utc as _now
                    update_state(
                        c, article_id,
                        **{err_col: str(e),
                           "last_failure_at": _now(),
                           "last_failed_stage": stage},
                    )
                    raise RuntimeError(f"{stage} failed: {e}") from e
            return {"stages_done": completed}
        finally:
            c.close()

    job = submit("pipeline", runner, label=f"{slug} · {','.join(selected)}", article_id=article_id)
    return RedirectResponse(f"/articles/{article_id}?job={job.id}", status_code=303)


@app.post("/articles/{article_id}/upload")
def action_upload(article_id: int):
    """Kick off a YouTube upload job for the assembled video."""
    conn = db()
    art = conn.execute("SELECT id, url FROM articles WHERE id=?", (article_id,)).fetchone()
    if not art:
        conn.close()
        raise HTTPException(404, "article not found")
    url = art["url"]
    slug = config.slugify(url)
    workdir = config.article_workdir(slug)
    conn.close()
    if not (workdir / "final.mp4").exists():
        raise HTTPException(400, "final.mp4 not found — assemble the video first")

    def runner(job: Job):
        c = init_db(config.DB_PATH)
        try:
            meta_path = workdir / "metadata.json"
            metadata = json.loads(meta_path.read_text()) if meta_path.exists() else {"url": url}
            video_id, watch_url = upload_for_article(workdir, metadata, c, article_id)
            return {"youtube_video_id": video_id, "url": watch_url}
        finally:
            c.close()

    job = submit("upload", runner, label=f"{slug} · YouTube", article_id=article_id)
    return RedirectResponse(f"/articles/{article_id}?job={job.id}", status_code=303)


# ────────────────────────── YouTube OAuth ──────────────────────────

@app.get("/auth/youtube")
def auth_youtube_start():
    try:
        url = authorization_url()
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    return RedirectResponse(url)


@app.get("/auth/youtube/callback")
def auth_youtube_callback(code: str = "", state: str = "", error: str = ""):
    if error:
        raise HTTPException(400, f"YouTube OAuth error: {error}")
    if not code:
        raise HTTPException(400, "missing 'code' in callback")
    complete_auth(code, state=state or None)
    return RedirectResponse("/settings?yt=connected", status_code=303)


@app.post("/auth/youtube/disconnect")
def auth_youtube_disconnect():
    if config.YOUTUBE_TOKEN_PATH.exists():
        config.YOUTUBE_TOKEN_PATH.unlink()
    return RedirectResponse("/settings?yt=disconnected", status_code=303)


@app.post("/articles/{article_id}/images/{idx}/regen")
def action_regen_image(article_id: int, idx: int):
    conn = db()
    state = get_state(conn, article_id)
    if not state or not state.get("script_path"):
        conn.close()
        raise HTTPException(400, "no script — run script first")
    slug = state["slug"]
    workdir = _slug_to_workdir(slug)
    script = json.loads(Path(state["script_path"]).read_text())
    conn.close()
    if idx < 1 or idx > len(script["scenes"]):
        raise HTTPException(400, f"image index out of range (1-{len(script['scenes'])})")
    scene = script["scenes"][idx - 1]
    # Delete then regen
    target = workdir / "images" / f"{idx:02d}.png"
    if target.exists():
        target.unlink()

    def runner(job: Job):
        print(f"regenerating image {idx} for {slug}")
        out = _gen_one_image(scene["image_prompt"], idx, workdir / "images")
        return {"image": out.name}

    job = submit("regen_image",
                 runner, label=f"{slug} · image #{idx}", article_id=article_id)
    return RedirectResponse(f"/articles/{article_id}?job={job.id}", status_code=303)


@app.post("/crawl/start")
def action_crawl_start(start_ym: str = Form(...), end_ym: str = Form(...)):
    import re
    def parse(s: str):
        m = re.fullmatch(r"(\d{4})-(\d{1,2})", s.strip())
        if not m:
            raise HTTPException(400, f"bad format: {s}, expected YYYY-MM")
        return int(m.group(1)), int(m.group(2))
    sy, sm = parse(start_ym)
    ey, em = parse(end_ym)
    if (sy, sm) > (ey, em):
        raise HTTPException(400, "start is after end")

    def runner(job: Job):
        # Run archive_crawler as a subprocess; capture its stdout into job log
        print(f"crawling {sy}-{sm:02d} ... {ey}-{em:02d}")
        proc = subprocess.Popen(
            ["uv", "run", "python", "archive_crawler.py",
             "--start", f"{sy}-{sm:02d}", "--end", f"{ey}-{em:02d}"],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        assert proc.stdout
        for line in proc.stdout:
            print(line.rstrip())
        proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"crawler exited with code {proc.returncode}")
        return {"range": f"{sy}-{sm:02d}..{ey}-{em:02d}"}

    job = submit("crawl", runner, label=f"{sy}-{sm:02d}..{ey}-{em:02d}")
    return RedirectResponse(f"/crawl?job={job.id}", status_code=303)


# ────────────────────────── HTMX partials / JSON ──────────────────────────

@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_status(request: Request, job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    resp = TEMPLATES.TemplateResponse(request, "partials/job_panel.html", {"job": job})
    # When a polled job FIRST transitions to done/failed, reload the page so
    # the new media (final.mp4, regenerated images, etc.) is visible instead of
    # the cached HTML. Send HX-Refresh at most ONCE per job to avoid an
    # endless reload loop when the page is revisited after the job is finished.
    if (job.status in ("done", "failed")
            and not job.refresh_consumed
            and request.headers.get("hx-request") == "true"):
        resp.headers["HX-Refresh"] = "true"
        job.refresh_consumed = True
    return resp


@app.get("/jobs/{job_id}/json")
def job_status_json(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return JSONResponse({
        "id": job.id, "kind": job.kind, "status": job.status,
        "log": job.log[-200:], "error": job.error, "label": job.label,
        "created_at": job.created_at, "started_at": job.started_at,
        "finished_at": job.finished_at,
    })


@app.get("/articles/{article_id}/stages", response_class=HTMLResponse)
def partial_stages(request: Request, article_id: int):
    conn = db()
    state = get_state(conn, article_id)
    conn.close()
    return TEMPLATES.TemplateResponse(request, "partials/stage_grid.html", {
        "stages": _stage_status(state),
        "article_id": article_id, "state": state,
    })


@app.get("/settings/ping")
def settings_ping():
    """Quick OpenRouter health check."""
    import httpx
    if not config.OPENROUTER_API_KEY:
        return {"ok": False, "error": "OPENROUTER_API_KEY not set"}
    try:
        r = httpx.get(f"{config.OPENROUTER_BASE_URL}/models",
                      headers={"Authorization": f"Bearer {config.OPENROUTER_API_KEY}"},
                      timeout=10)
        if r.status_code == 200:
            n = len(r.json().get("data", []))
            return {"ok": True, "models_available": n}
        return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:200]}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
