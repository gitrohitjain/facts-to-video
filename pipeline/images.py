"""Generate vertical still images via Seedream 4.5 on OpenRouter.

OpenRouter exposes image-capable models through its chat completions endpoint with
`modalities=["image", "text"]`. The model returns base64 PNG/JPEG data in the
message; we decode and save it. If the model returns a URL instead, we fetch.
"""
from __future__ import annotations

import base64
import re
from pathlib import Path

import httpx

from .config import MODEL_IMAGE, VIDEO_W, VIDEO_H, openrouter_client, OPENROUTER_API_KEY, OPENROUTER_BASE_URL
from .db import update_state, now_utc


def _save_image_bytes(data: bytes, path: Path) -> None:
    path.write_bytes(data)


def _data_url_to_bytes(s: str) -> bytes | None:
    m = re.match(r"data:image/[^;]+;base64,(.+)", s)
    if not m:
        return None
    return base64.b64decode(m.group(1))


def generate_image_to_path(prompt: str, out_path: Path,
                           style_suffix: str | None = None) -> Path:
    """Call OpenRouter image-capable chat completion; save PNG to out_path."""
    default_style = (
        f"STYLE: cinematic, photographic, vertical 9:16 ({VIDEO_W}x{VIDEO_H}), "
        "shallow depth of field, dramatic lighting, no text or watermarks, "
        "high detail, editorial quality."
    )
    full_prompt = f"{prompt}\n\n{style_suffix or default_style}"

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    # Use modalities=["image"] — image-only models like bytedance-seed/seedream-4.5
    # 404 on ["image", "text"] ("No endpoints found that support the requested
    # output modalities"). Nano Banana 2 / GPT-image* accept either; the
    # single-element form is the canonical OpenRouter shape for image output.
    payload = {
        "model": MODEL_IMAGE,
        "modalities": ["image"],
        "messages": [{"role": "user", "content": full_prompt}],
    }
    r = httpx.post(f"{OPENROUTER_BASE_URL}/chat/completions",
                   headers=headers, json=payload, timeout=180)
    r.raise_for_status()
    body = r.json()

    msg = body["choices"][0]["message"]
    images = msg.get("images") or []
    if not images:
        parts = msg.get("content") if isinstance(msg.get("content"), list) else []
        for p in parts or []:
            if p.get("type") == "image_url":
                images.append({"image_url": p["image_url"]})

    if not images:
        raise RuntimeError(f"No image returned. Response keys: {list(msg.keys())}")

    url_field = images[0]["image_url"]
    if isinstance(url_field, dict):
        url_field = url_field.get("url", "")

    data_bytes = _data_url_to_bytes(url_field)
    if data_bytes is None:
        img_resp = httpx.get(url_field, timeout=60, follow_redirects=True)
        img_resp.raise_for_status()
        data_bytes = img_resp.content
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _save_image_bytes(data_bytes, out_path)
    return out_path


def _generate_one(prompt: str, idx: int, out_dir: Path) -> Path:
    """Compatibility wrapper: generate a scene image to {idx:02d}.png."""
    return generate_image_to_path(prompt, out_dir / f"{idx:02d}.png")


def generate_images(script: dict, workdir: Path, conn, article_id: int) -> list[Path]:
    out_dir = workdir / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, scene in enumerate(script["scenes"], start=1):
        target = out_dir / f"{i:02d}.png"
        if target.exists() and target.stat().st_size > 0:
            print(f"  [{i}] cached: {target.name}")
            paths.append(target)
            continue
        print(f"  [{i}] generating ({MODEL_IMAGE})...")
        p = _generate_one(scene["image_prompt"], i, out_dir)
        paths.append(p)

    update_state(
        conn, article_id,
        images_at=now_utc(),
        images_dir=str(out_dir),
        image_count=len(paths),
        images_error=None,
    )
    print(f"  ✓ {len(paths)} images in {out_dir}")
    return paths
