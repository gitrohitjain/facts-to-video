"""Generate narration audio via TTS + build word-aligned captions.

Primary path: **OpenAI's dedicated TTS endpoint** (/v1/audio/speech). Proper
text-to-speech engine — returns MP3 directly, reads input verbatim, supports
instruction-tuning on gpt-4o-mini-tts / gpt-4o-tts. This is the recommended
path; set OPENAI_API_KEY in .env.

Fallback path: OpenRouter's gpt-audio* via chat completions with streaming
PCM16. Works, but the model is conversational and sometimes adds intros or
paraphrases. Used only when OPENAI_API_KEY is unset.

Captions: after the audio file is written, faster-whisper transcribes it on
CPU to produce **word-accurate** SRT timestamps that match what was actually
spoken (not what the script said). Falls back to char-weighted estimation if
whisper isn't available.
"""
from __future__ import annotations

import base64
import json
import subprocess
import wave
from pathlib import Path

import httpx

from . import config
from .config import (
    MODEL_TTS, OPENROUTER_API_KEY, OPENROUTER_BASE_URL,
    OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_TTS_MODEL,
    OPENAI_TTS_VOICE, OPENAI_TTS_INSTRUCTIONS,
)
from .db import update_state, now_utc

VOICE_NAME = "alloy"        # OpenRouter-fallback voice
PCM_SAMPLE_RATE = 24000     # OpenAI's pcm16 streaming default


def _build_full_text(script: dict) -> str:
    parts = [script["hook"]["text"].strip()]
    for s in script["scenes"]:
        parts.append(s["narration"].strip())
    return " ".join(parts)


def _format_srt_time(t: float) -> str:
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t - h * 3600 - m * 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def _chunk_words(words: list[str], target: int = 3) -> list[list[str]]:
    """Group words into chunks of ~`target` words, breaking on natural punctuation."""
    chunks: list[list[str]] = []
    cur: list[str] = []
    for w in words:
        cur.append(w)
        ends_punct = w[-1:] in ".!?,:;—"
        if len(cur) >= target or (ends_punct and len(cur) >= 2):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def _build_srt_estimated(script: dict, total_duration_s: float,
                         words_per_caption: int = 3) -> str:
    """Char-weighted fallback when whisper alignment isn't available.

    Timings are distributed proportional to character count across the actual
    audio duration. Less accurate than whisper but never requires the model.
    """
    narrations = [script["hook"]["text"].strip()] + [s["narration"].strip() for s in script["scenes"]]
    total_chars = max(sum(len(n) + 1 for n in narrations), 1)

    entries: list[tuple[float, float, str]] = []
    cursor_s = 0.0
    for narration in narrations:
        narration_dur = (len(narration) + 1) / total_chars * total_duration_s
        words = narration.split()
        if not words:
            cursor_s += narration_dur
            continue
        chunks = _chunk_words(words, target=words_per_caption)
        chunk_chars = [sum(len(w) for w in c) + len(c) for c in chunks]
        total_cc = max(sum(chunk_chars), 1)
        t = cursor_s
        for chunk, cc in zip(chunks, chunk_chars):
            chunk_dur = narration_dur * cc / total_cc
            entries.append((t, t + chunk_dur, " ".join(chunk)))
            t += chunk_dur
        cursor_s += narration_dur

    return _entries_to_srt(entries)


def _entries_to_srt(entries: list[tuple[float, float, str]]) -> str:
    lines = []
    for i, (start, end, text) in enumerate(entries, 1):
        lines.append(f"{i}\n{_format_srt_time(start)} --> {_format_srt_time(end)}\n{text}\n")
    return "\n".join(lines)


def _build_srt_whisper(audio_path: Path, words_per_caption: int = 3,
                       model_size: str = "tiny.en") -> str:
    """Transcribe the actual generated audio and build word-accurate captions.

    `tiny.en` (~75 MB) is downloaded on first use and cached. For ~45s of clear
    TTS narration it runs in a few seconds on CPU.
    """
    from faster_whisper import WhisperModel  # local import → only paid on first use

    print(f"  aligning captions with whisper ({model_size})...")
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, info = model.transcribe(
        str(audio_path),
        word_timestamps=True,
        vad_filter=False,
        condition_on_previous_text=False,
        beam_size=1,
    )

    # Flatten all words from all segments
    all_words: list[tuple[float, float, str]] = []
    for seg in segments:
        if not seg.words:
            continue
        for w in seg.words:
            text = w.word.strip()
            if text:
                all_words.append((float(w.start), float(w.end), text))

    if not all_words:
        raise RuntimeError("whisper returned no words")

    # Chunk consecutive words into 3-word captions, with sentence-end breaks
    entries: list[tuple[float, float, str]] = []
    buf: list[tuple[float, float, str]] = []
    for w in all_words:
        buf.append(w)
        ends_punct = w[2][-1:] in ".!?,:;—"
        if len(buf) >= words_per_caption or (ends_punct and len(buf) >= 2):
            start = buf[0][0]
            end = buf[-1][1]
            text = " ".join(b[2] for b in buf)
            entries.append((start, end, text))
            buf = []
    if buf:
        start, end = buf[0][0], buf[-1][1]
        entries.append((start, end, " ".join(b[2] for b in buf)))

    print(f"  ✓ aligned {len(all_words)} words → {len(entries)} captions")
    return _entries_to_srt(entries)


def _build_srt(script: dict, audio_path: Path, total_duration_s: float,
               words_per_caption: int = 3) -> str:
    """Prefer whisper-based alignment; fall back to char-weighted timings."""
    try:
        return _build_srt_whisper(audio_path, words_per_caption=words_per_caption)
    except Exception as e:
        print(f"  WARN: whisper alignment failed ({e!r}); falling back to char-weighted")
        return _build_srt_estimated(script, total_duration_s, words_per_caption)


def _post_audio_speech(text: str, out_path: Path, *,
                       base_url: str, api_key: str, model: str,
                       voice: str = "alloy",
                       instructions: str | None = None) -> None:
    """POST to an OpenAI-compatible /audio/speech endpoint.

    Works against either api.openai.com (direct) or openrouter.ai (proxied,
    with model IDs like 'openai/gpt-4o-mini-tts-2025-12-15'). The endpoint
    returns MP3 bytes directly in the response body — no SSE / no PCM.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: dict = {
        "model": model,
        "input": text,
        "voice": voice,
        "response_format": "mp3",
    }
    # `instructions` only takes effect on gpt-4o-mini-tts / gpt-4o-tts and is
    # ignored by tts-1*; safe to send unconditionally.
    if instructions:
        payload["instructions"] = instructions

    r = httpx.post(f"{base_url}/audio/speech",
                   headers=headers, json=payload, timeout=300)
    if r.status_code != 200:
        body = r.text[:400]
        raise RuntimeError(f"TTS /audio/speech failed: HTTP {r.status_code} — {body}")
    ctype = r.headers.get("content-type", "")
    if "audio" not in ctype:
        raise RuntimeError(f"TTS returned non-audio content-type ({ctype}): {r.text[:200]}")
    if not r.content:
        raise RuntimeError("TTS returned empty body")
    out_path.write_bytes(r.content)


def _openai_tts(text: str, out_path: Path) -> None:
    """OpenAI-direct TTS via /audio/speech (api.openai.com)."""
    _post_audio_speech(
        text, out_path,
        base_url=OPENAI_BASE_URL, api_key=OPENAI_API_KEY,
        model=OPENAI_TTS_MODEL, voice=OPENAI_TTS_VOICE,
        instructions=OPENAI_TTS_INSTRUCTIONS,
    )


def _openrouter_tts(text: str, out_path: Path) -> None:
    """OpenRouter TTS via /audio/speech — works for dedicated TTS models like
    `openai/gpt-4o-mini-tts-*` (verified by isolation test). Raises on 404 so
    callers can fall back to the chat-completions PCM16 path for conversational
    audio models (openai/gpt-audio*)."""
    _post_audio_speech(
        text, out_path,
        base_url=OPENROUTER_BASE_URL, api_key=OPENROUTER_API_KEY,
        model=MODEL_TTS, voice=OPENAI_TTS_VOICE,
        instructions=OPENAI_TTS_INSTRUCTIONS,
    )


def _stream_pcm16(text: str) -> bytes:
    """POST to chat completions with streaming + pcm16 audio; concatenate PCM bytes."""
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    # gpt-audio* is a conversational model and tends to add intros / paraphrase
    # the input if asked nicely. Frame the request as a strict TTS task with
    # explicit delimiters; deliver the text exactly as given.
    user_msg = (
        "You are a text-to-speech engine. Your only output is spoken audio of "
        "the EXACT text below — read it word-for-word, in a confident, engaging "
        "science-journalist tone. Do NOT add greetings, introductions, "
        "acknowledgements ('Sure', 'Absolutely', 'Let's break it down'), "
        "summaries, or commentary. Do NOT paraphrase. Start speaking from the "
        "first word of the text and stop at the last.\n\n"
        "<<<TEXT_TO_SPEAK_BEGIN>>>\n"
        f"{text}\n"
        "<<<TEXT_TO_SPEAK_END>>>"
    )
    payload = {
        "model": MODEL_TTS,
        "modalities": ["text", "audio"],
        "audio": {"voice": VOICE_NAME, "format": "pcm16"},
        "stream": True,
        "temperature": 0,
        "messages": [
            {"role": "user", "content": user_msg},
        ],
    }

    pcm = bytearray()
    with httpx.stream("POST", f"{OPENROUTER_BASE_URL}/chat/completions",
                      headers=headers, json=payload, timeout=300) as r:
        if r.status_code == 404 and "guardrail" in r.text:
            raise RuntimeError(
                "OpenRouter privacy/data-policy is blocking audio models. "
                "Enable provider data sharing at https://openrouter.ai/settings/privacy"
            )
        if r.status_code != 200:
            body = r.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"TTS request failed: HTTP {r.status_code} — {body[:400]}")

        for line in r.iter_lines():
            if not line or line.startswith(":"):
                continue
            if line.startswith("data: "):
                line = line[6:]
            if line.strip() == "[DONE]":
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            # Surface mid-stream errors (some providers send them as a chunk)
            if isinstance(obj.get("error"), dict):
                meta = obj["error"].get("metadata", {})
                raw = meta.get("raw") or obj["error"].get("message")
                raise RuntimeError(f"TTS stream error: {raw}")
            delta = obj.get("choices", [{}])[0].get("delta", {})
            audio = delta.get("audio")
            if isinstance(audio, dict) and audio.get("data"):
                pcm += base64.b64decode(audio["data"])

    if not pcm:
        raise RuntimeError("TTS stream returned no audio data")
    return bytes(pcm)


def _pcm_to_wav(pcm: bytes, path: Path) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)             # 16-bit
        w.setframerate(PCM_SAMPLE_RATE)
        w.writeframes(pcm)


def _wav_to_mp3(wav: Path, mp3: Path) -> None:
    res = subprocess.run(
        ["ffmpeg", "-y", "-i", str(wav), "-codec:a", "libmp3lame", "-q:a", "4", str(mp3)],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg WAV→MP3 failed:\n{res.stderr[-1000:]}")


def synthesize_voice(script: dict, workdir: Path, conn, article_id: int) -> tuple[Path, Path]:
    audio_dir = workdir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    audio_path = audio_dir / "voiceover.mp3"
    captions_path = audio_dir / "captions.srt"

    text = _build_full_text(script)

    # Routing:
    #   1. If OPENAI_API_KEY is set → OpenAI direct /audio/speech (best path)
    #   2. Else → OpenRouter /audio/speech with MODEL_TTS (works for the
    #      dedicated TTS family: openai/gpt-4o-mini-tts*, openai/tts-1*, etc.)
    #   3. If OpenRouter /audio/speech 404s (model is conversational, e.g.
    #      openai/gpt-audio*), fall back to chat-completions streaming PCM16.
    if OPENAI_API_KEY:
        print(f"  TTS via OpenAI /audio/speech ({OPENAI_TTS_MODEL}, voice={OPENAI_TTS_VOICE}) — {len(text)} chars")
        _openai_tts(text, audio_path)
    else:
        try:
            print(f"  TTS via OpenRouter /audio/speech ({MODEL_TTS}, voice={OPENAI_TTS_VOICE}) — {len(text)} chars")
            _openrouter_tts(text, audio_path)
        except RuntimeError as e:
            if "404" not in str(e) and "405" not in str(e):
                raise
            # Conversational audio model → use chat-completions streaming PCM16
            print(f"  /audio/speech not supported for {MODEL_TTS}; falling back to streaming PCM16…")
            pcm = _stream_pcm16(text)
            wav_tmp = audio_dir / "voiceover.wav"
            _pcm_to_wav(pcm, wav_tmp)
            _wav_to_mp3(wav_tmp, audio_path)
            wav_tmp.unlink(missing_ok=True)

    # Confirm what we actually got
    import subprocess
    duration_s = float(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
    ]).strip())
    print(f"  audio written: {audio_path} ({audio_path.stat().st_size:,} bytes, {duration_s:.1f}s)")

    captions_path.write_text(
        _build_srt(script, audio_path, total_duration_s=duration_s),
        encoding="utf-8",
    )

    update_state(
        conn, article_id,
        voiced_at=now_utc(),
        audio_path=str(audio_path),
        captions_path=str(captions_path),
        voice_error=None,
    )
    print(f"  ✓ audio: {audio_path}  captions: {captions_path}")
    return audio_path, captions_path
