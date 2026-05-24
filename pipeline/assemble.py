"""Assemble the final video with FFmpeg.

Layout:
  [opener.mp4 4-8s, scaled/padded to 1080x1920]
  + [each still → Ken Burns pan/zoom for scene.duration_s]
  concatenated
  - voiceover.mp3 overlaid on the full track (replacing opener's original audio)
  - captions.srt burned in as subtitles

Strategy:
  1. Render each still to a per-scene mp4 with zoompan (Ken Burns).
  2. Normalize opener: scale+pad to 1080x1920, strip audio, trim to declared duration.
  3. Concat all clips (concat demuxer).
  4. Mux narration audio + burn subtitles.
"""
from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

from .config import VIDEO_W, VIDEO_H, VIDEO_FPS
from .db import update_state, now_utc


def _run(cmd: list[str]) -> None:
    """Run ffmpeg with stderr surfaced on failure."""
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {shlex.join(cmd)}\n{res.stderr[-2000:]}")


def _render_still_kenburns(image: Path, duration_s: float, out: Path, idx: int) -> None:
    """One image → mp4 with zoompan Ken Burns effect, 1080x1920, fps 30."""
    frames = max(1, int(round(duration_s * VIDEO_FPS)))
    # Alternate zoom direction by scene index for visual variety
    zoom_in = (idx % 2 == 0)
    if zoom_in:
        # slow zoom in, anchored mid-frame
        zoompan = (
            f"scale={VIDEO_W*4}:-1,"
            f"zoompan=z='min(zoom+0.0015,1.4)':d={frames}:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"s={VIDEO_W}x{VIDEO_H}:fps={VIDEO_FPS}"
        )
    else:
        zoompan = (
            f"scale={VIDEO_W*4}:-1,"
            f"zoompan=z='if(lte(zoom,1.0),1.4,max(1.001,zoom-0.0015))':d={frames}:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"s={VIDEO_W}x{VIDEO_H}:fps={VIDEO_FPS}"
        )
    cmd = [
        "ffmpeg", "-y", "-loop", "1", "-i", str(image),
        "-t", f"{duration_s:.3f}",
        "-vf", zoompan,
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(VIDEO_FPS),
        "-preset", "fast", "-crf", "20",
        str(out),
    ]
    _run(cmd)


def _normalize_opener(src: Path, duration_s: float, out: Path) -> None:
    """Scale/pad opener to 1080x1920, strip its audio, clip to duration_s."""
    vf = (
        f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=decrease,"
        f"pad={VIDEO_W}:{VIDEO_H}:(ow-iw)/2:(oh-ih)/2:black,"
        f"setsar=1,fps={VIDEO_FPS}"
    )
    cmd = [
        "ffmpeg", "-y", "-i", str(src), "-t", f"{duration_s:.3f}",
        "-vf", vf, "-an",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-preset", "fast", "-crf", "20",
        str(out),
    ]
    _run(cmd)


def _concat_clips(clips: list[Path], out: Path) -> None:
    listfile = out.with_suffix(".txt")
    listfile.write_text("\n".join(f"file '{p.resolve()}'" for p in clips), encoding="utf-8")
    cmd = [
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
        "-c", "copy", str(out),
    ]
    _run(cmd)
    listfile.unlink(missing_ok=True)


def _mux_audio_and_subs(video: Path, audio: Path, subs: Path, out: Path) -> None:
    """Overlay narration audio + burn captions. Truncate to shortest stream."""
    # Reels/Shorts follow-along caption style. Note: when ffmpeg's subtitles
    # filter converts SRT → ASS, it uses the default canvas (PlayResX=384,
    # PlayResY=288), so FontSize, MarginV, etc. are in those small units —
    # they get scaled up to the output (1080x1920) at render time.
    #
    # FontSize=18  → ~120 px tall on 1920-high output (prominent but readable)
    # MarginV=90   → captions sit roughly 1/3 up from the bottom
    style = (
        "FontName=Arial,FontSize=18,Bold=1,"
        "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
        "BorderStyle=1,Outline=3,Shadow=1,"
        "Alignment=2,MarginV=90,MarginL=20,MarginR=20"
    )
    # ffmpeg subtitles filter expects escaped path
    sub_path = str(subs).replace(":", r"\:").replace("'", r"\'")
    vf = f"subtitles='{sub_path}':force_style='{style}'"
    cmd = [
        "ffmpeg", "-y", "-i", str(video), "-i", str(audio),
        "-vf", vf,
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "20",
        "-c:a", "aac", "-b:a", "192k",
        "-shortest",
        str(out),
    ]
    _run(cmd)


def assemble(script: dict, workdir: Path, conn, article_id: int) -> Path:
    images_dir = workdir / "images"
    opener_src = workdir / "opener" / "opener.mp4"
    audio = workdir / "audio" / "voiceover.mp3"
    subs = workdir / "audio" / "captions.srt"
    tmp = workdir / "tmp"
    tmp.mkdir(exist_ok=True)

    clips = []

    # Opener
    if opener_src.exists():
        norm = tmp / "00_opener.mp4"
        _normalize_opener(opener_src, float(script["hook"]["duration_s"]), norm)
        clips.append(norm)
    else:
        print("  (no opener found — skipping)")

    # Scene stills
    for i, scene in enumerate(script["scenes"], start=1):
        img = images_dir / f"{i:02d}.png"
        clip = tmp / f"{i:02d}.mp4"
        _render_still_kenburns(img, float(scene["duration_s"]), clip, i)
        clips.append(clip)

    silent = tmp / "silent.mp4"
    _concat_clips(clips, silent)

    final = workdir / "final.mp4"
    _mux_audio_and_subs(silent, audio, subs, final)

    # Cleanup tmp
    for f in tmp.glob("*"):
        f.unlink()
    tmp.rmdir()

    update_state(
        conn, article_id,
        assembled_at=now_utc(),
        final_video_path=str(final),
        assemble_error=None,
    )
    print(f"  ✓ final video: {final}")
    return final
