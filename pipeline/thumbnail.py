"""Generate a YouTube-thumbnail-style image for the article.

Approach:
  1. Generate a vertical 9:16 background image via the same image model used
     for scene stills, prompted for high-contrast / cinematic / editorial style
     with the main subject in the upper third (so the lower half is free for
     text overlay).
  2. Pillow composites a punchy 3–6 word headline on top, with bold white
     text + heavy black stroke + a darkening gradient at the bottom for
     readability against any background.
  3. Output: data/articles/<slug>/thumbnail.jpg (≤ 2 MB, JPEG q92).

The thumbnail is automatically attached to the YouTube video after upload
when both are present (see pipeline/youtube.py).
"""
from __future__ import annotations

import re
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .config import VIDEO_W, VIDEO_H
from .db import now_utc, update_state
from .images import generate_image_to_path

# Match the video aspect ratio (9:16). YouTube accepts 9:16 for Shorts;
# 1080x1920 stays well under the 2 MB limit at JPEG quality 92.
THUMB_W = VIDEO_W
THUMB_H = VIDEO_H

# Candidate fonts (first one that exists wins). Liberation/DejaVu ship on
# most Linux distros; Arial is the macOS default.
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


# ────────────────────────── helpers ──────────────────────────

def _find_font(size: int) -> ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def _build_image_prompt(hook: dict) -> str:
    base = (hook.get("video_prompt") or hook.get("image_prompt") or "").strip()
    return (
        f"YouTube Shorts thumbnail composition. Subject: {base}\n\n"
        "Cinematic close-up with high visual impact. Vibrant saturated colors "
        "that POP — bold contrast, rim lighting, dramatic shadows. The single "
        "main subject is positioned in the UPPER HALF of the frame. Leave the "
        "BOTTOM HALF visually simple (sky, dark gradient, blurred backdrop, or "
        "negative space) so a text overlay can sit there cleanly. Eye-catching, "
        "scroll-stopping, editorial / movie-poster aesthetic. Photographic or "
        "hyperrealistic CGI. NO text, NO captions, NO watermarks, NO logos."
    )


def _make_headline(hook_text: str, max_words: int = 6) -> str:
    """Take the article's hook and turn it into a 3-6 word punchy headline."""
    # Strip leading filler phrases that LLMs tend to use
    cleaned = re.sub(r"^(scientists|researchers|just|the team|here['']s)\s+", "",
                     hook_text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"[–——,;:!?]", " ", cleaned)
    words = [w for w in re.split(r"\s+", cleaned) if w]
    if not words:
        words = hook_text.split()[:max_words]
    # Cap at max_words, ending on a "complete" word (not a preposition)
    keep = words[:max_words]
    while len(keep) > 3 and keep[-1].lower() in {"a", "an", "the", "of", "in", "on", "and", "or", "to", "for", "with"}:
        keep.pop()
    return " ".join(keep).upper().strip(".!?,;: ")


def _wrap_to_lines(text: str, draw: ImageDraw.ImageDraw, font: ImageFont.ImageFont,
                   max_width: int) -> list[str]:
    """Greedy word-wrap so each line fits within max_width pixels."""
    words = text.split()
    lines: list[str] = []
    current: list[str] = []
    for w in words:
        trial = " ".join(current + [w])
        bbox = draw.textbbox((0, 0), trial, font=font, stroke_width=8)
        if (bbox[2] - bbox[0]) <= max_width or not current:
            current.append(w)
        else:
            lines.append(" ".join(current))
            current = [w]
    if current:
        lines.append(" ".join(current))
    return lines


def _draw_bottom_gradient(img: Image.Image, fraction: float = 0.55) -> Image.Image:
    """Darken the bottom `fraction` of the image with a vertical gradient.
    Ensures bright backgrounds don't drown out the headline text."""
    w, h = img.size
    start_y = int(h * (1 - fraction))
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    px = overlay.load()
    for y in range(start_y, h):
        t = (y - start_y) / max(1, h - start_y)
        # ease-in: alpha grows faster near the bottom
        alpha = int(230 * (t ** 1.4))
        for x in range(w):
            px[x, y] = (0, 0, 0, alpha)
    return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")


def _draw_accent_bar(draw: ImageDraw.ImageDraw, y: int, x_center: int,
                     width: int = 220, height: int = 16,
                     color: tuple[int, int, int] = (255, 90, 60)) -> None:
    """Brand accent: a chunky orange bar above the headline for visual punch."""
    draw.rectangle(
        [x_center - width // 2, y, x_center + width // 2, y + height],
        fill=color,
    )


def _overlay_text(bg_path: Path, headline: str, out_path: Path) -> None:
    img = Image.open(bg_path).convert("RGB").resize((THUMB_W, THUMB_H), Image.LANCZOS)
    img = _draw_bottom_gradient(img, fraction=0.55)
    draw = ImageDraw.Draw(img)

    # Auto-size: shrink the font until the headline fits in max 3 lines
    max_width = int(THUMB_W * 0.86)
    for size in (170, 150, 130, 115, 100, 90):
        font = _find_font(size)
        lines = _wrap_to_lines(headline, draw, font, max_width)
        if len(lines) <= 3:
            break

    line_heights = []
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font, stroke_width=8)
        line_heights.append(bbox[3] - bbox[1])
    line_gap = int(size * 0.08)
    total_h = sum(line_heights) + line_gap * (len(lines) - 1)

    # Anchor the headline block near the bottom (with margin)
    bottom_margin = int(THUMB_H * 0.10)
    y = THUMB_H - bottom_margin - total_h
    _draw_accent_bar(draw, y - 40, THUMB_W // 2)

    for i, line in enumerate(lines):
        bbox = draw.textbbox((0, 0), line, font=font, stroke_width=8)
        w = bbox[2] - bbox[0]
        x = (THUMB_W - w) // 2
        draw.text(
            (x, y), line, font=font, fill=(255, 255, 255),
            stroke_width=8, stroke_fill=(0, 0, 0),
        )
        y += line_heights[i] + line_gap

    img.save(out_path, "JPEG", quality=92, optimize=True)


# ────────────────────────── public API ──────────────────────────

def generate_thumbnail(script: dict, workdir: Path, conn, article_id: int) -> Path:
    """Generate thumbnail.jpg from the script's hook. Always regenerates so the
    user can tune the headline by deleting the file or re-running the stage."""
    out_path = workdir / "thumbnail.jpg"
    raw_path = workdir / "thumbnail_bg.png"

    hook = script["hook"]
    print(f"  generating thumbnail background...")
    style_suffix = (
        f"STYLE: vertical 9:16 ({THUMB_W}x{THUMB_H}), cinematic, dramatic "
        "lighting, vibrant saturated colors, high contrast, photographic, "
        "editorial / movie-poster aesthetic, eye-catching, no text or watermarks."
    )
    generate_image_to_path(_build_image_prompt(hook), raw_path, style_suffix=style_suffix)

    headline = _make_headline(hook["text"])
    print(f"  headline: {headline!r}")
    _overlay_text(raw_path, headline, out_path)

    update_state(
        conn, article_id,
        thumbnail_at=now_utc(),
        thumbnail_path=str(out_path),
        thumbnail_error=None,
    )
    print(f"  ✓ thumbnail: {out_path}")
    return out_path
