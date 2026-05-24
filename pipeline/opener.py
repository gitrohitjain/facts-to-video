"""Generate a 4-8s opener for the video hook.

Preferred path: Veo Lite (or any other video-output model) on OpenRouter via
`modalities=["video", "text"]`. As of 2026-05-24 OpenRouter exposes zero
video-output models, so by default `MODEL_VIDEO` is empty and we fall back to
a Ken-Burns-animated still rendered from the first scene image. If a video
model becomes available, set `MODEL_VIDEO` in `.env` to enable the live path.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import httpx

from .config import (
    MODEL_VIDEO, VIDEO_W, VIDEO_H, VIDEO_FPS,
    OPENROUTER_API_KEY, OPENROUTER_BASE_URL,
)
from .db import update_state, now_utc


def _post_video_job(prompt: str, duration_s: int) -> dict:
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    full_prompt = (
        f"{prompt}\n\n"
        f"STYLE: cinematic, vertical 9:16 ({VIDEO_W}x{VIDEO_H}), {duration_s}s long, "
        "dynamic camera move, dramatic lighting, photoreal, no text overlay."
    )
    payload = {
        "model": MODEL_VIDEO,
        "modalities": ["video", "text"],
        "messages": [{"role": "user", "content": full_prompt}],
        "metadata": {"duration_seconds": duration_s, "aspect_ratio": "9:16"},
    }
    r = httpx.post(f"{OPENROUTER_BASE_URL}/chat/completions",
                   headers=headers, json=payload, timeout=180)
    r.raise_for_status()
    return r.json()


def _extract_video_url(body: dict) -> str | None:
    msg = body["choices"][0]["message"]
    # Likely shapes (mirror image-output: dedicated `videos` array, or content parts)
    vids = msg.get("videos") or []
    if not vids:
        parts = msg.get("content") if isinstance(msg.get("content"), list) else []
        for p in parts or []:
            if p.get("type") in ("video_url", "video"):
                vids.append(p)
    if not vids:
        return None
    v = vids[0]
    if isinstance(v, dict):
        u = v.get("video_url") or v.get("url")
        if isinstance(u, dict):
            return u.get("url")
        return u
    return None


def _still_fallback_opener(images_dir: Path, duration_s: float, out_path: Path) -> None:
    """Render an animated Ken-Burns clip from the first scene image as a substitute opener."""
    src = images_dir / "01.png"
    if not src.exists():
        raise RuntimeError(f"opener fallback needs {src} — generate images first")
    frames = max(1, int(round(duration_s * VIDEO_FPS)))
    # Aggressive zoom in for an attention-grabbing hook
    zoompan = (
        f"scale={VIDEO_W*4}:-1,"
        f"zoompan=z='min(zoom+0.0025,1.6)':d={frames}:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"s={VIDEO_W}x{VIDEO_H}:fps={VIDEO_FPS}"
    )
    cmd = [
        "ffmpeg", "-y", "-loop", "1", "-i", str(src),
        "-t", f"{duration_s:.3f}", "-vf", zoompan,
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(VIDEO_FPS),
        "-preset", "fast", "-crf", "20",
        str(out_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"opener fallback ffmpeg failed:\n{res.stderr[-1500:]}")


def generate_opener(script: dict, workdir: Path, conn, article_id: int) -> Path:
    out_dir = workdir / "opener"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "opener.mp4"
    if out_path.exists() and out_path.stat().st_size > 0:
        print(f"  cached: {out_path}")
        update_state(conn, article_id, opener_at=now_utc(), opener_path=str(out_path), opener_error=None)
        return out_path

    dur = float(script["hook"]["duration_s"])
    dur = max(4.0, min(dur, 8.0))

    if not MODEL_VIDEO:
        # The Ken-Burns animation is the intended behavior when MODEL_VIDEO
        # isn't set — surface it in the log, but don't store it as an error.
        print(f"  MODEL_VIDEO not set — using Ken-Burns still fallback ({dur:.1f}s)")
        _still_fallback_opener(workdir / "images", dur, out_path)
        update_state(conn, article_id, opener_at=now_utc(),
                     opener_path=str(out_path), opener_error=None)
        print(f"  ✓ opener (fallback): {out_path}")
        return out_path

    prompt = script["hook"]["video_prompt"]
    print(f"  video gen ({MODEL_VIDEO}) — {int(round(dur))}s hook")
    body = _post_video_job(prompt, int(round(dur)))
    url = _extract_video_url(body)
    if not url:
        raise RuntimeError(f"No video URL in response. message keys: {list(body['choices'][0]['message'].keys())}")

    print(f"  downloading {url}")
    vid = httpx.get(url, timeout=300, follow_redirects=True)
    vid.raise_for_status()
    out_path.write_bytes(vid.content)

    update_state(conn, article_id, opener_at=now_utc(), opener_path=str(out_path), opener_error=None)
    print(f"  ✓ opener: {out_path}")
    return out_path
