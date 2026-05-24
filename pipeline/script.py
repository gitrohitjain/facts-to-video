"""Generate a structured 30-60s video script from article markdown.

Output schema (script.json):
{
  "title": "...",
  "hook": {"text": "...", "duration_s": 6, "video_prompt": "..."},
  "scenes": [
    {"narration": "...", "duration_s": 5.0, "image_prompt": "...", "caption": "..."}
    , ...
  ],
  "total_duration_s": 45.3
}

The hook drives the Veo Lite 4–8s opener; each scene drives one still + narration chunk.
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import MODEL_SCRIPT, MIN_SECONDS, MAX_SECONDS, OPENER_SECONDS, openrouter_client
from .db import update_state, now_utc

SYSTEM_PROMPT = """You write short-form vertical-video scripts (TikTok/Reels/Shorts).
Given an article (plus any background context), produce a CAPTIVATING script that:

- Opens with a 4-8 second visual HOOK: one bold sentence + a vivid cinematic video prompt.
- Then 5-7 SCENES, each ~4-7 seconds. Each scene has:
    - narration: ONE punchy sentence (8-22 words) — present tense, active voice, no filler.
    - image_prompt: cinematic, ultra-detailed prompt for a still image (vertical 9:16,
      photographic or rendered, specify subject + setting + mood + lighting). NO text in image.
    - caption: 2-6 words of on-screen text (the gist of the narration).
    - duration_s: float in 4.0-7.0.
- Total runtime (hook + scenes) MUST be between {min_s} and {max_s} seconds inclusive.
- Keep facts STRICTLY from the source. No invented numbers or quotes.
- Voice: confident science-journalist, slightly breathless ("Here's the wild part…").
- Avoid generic stock-image prompts ("scientist in lab"). Be specific to THIS story.

Return ONLY valid JSON matching the schema. No markdown fence, no commentary."""


def _script_user_prompt(article_md: str) -> str:
    return (
        "SOURCE ARTICLE (markdown):\n\n"
        f"{article_md}\n\n"
        "Now produce the JSON script."
    )


_HOOK_ALIASES = ("hook", "intro", "opening", "opener", "teaser")
_SCENES_ALIASES = ("scenes", "segments", "shots", "clips", "beats", "sections")


def _unwrap(data):
    """Coerce the LLM's response into {hook, scenes, ...} shape.

    Handles three common malformations:
      1. Envelope wrapping:  {"script": {hook, scenes}} or {"video_script": {...}}
      2. Alternate names:    {"intro": ..., "segments": [...]}
      3. Bare scenes list:   [{narration, ...}, {narration, ...}]  (no hook)
    """
    # Bare list → wrap as scenes with first item as hook
    if isinstance(data, list):
        if not data:
            return {}
        first = data[0] if isinstance(data[0], dict) else {}
        return {
            "hook": {
                "text": first.get("narration") or first.get("text", ""),
                "video_prompt": first.get("image_prompt") or first.get("video_prompt", ""),
                "duration_s": first.get("duration_s", 6.0),
            },
            "scenes": data[1:] if len(data) > 1 else data,
        }
    if not isinstance(data, dict):
        return {}

    # Direct match — fast path
    if "hook" in data and "scenes" in data:
        return data

    # Envelope unwrap: single-key dict whose value is the real script
    if len(data) == 1:
        inner = next(iter(data.values()))
        unwrapped = _unwrap(inner)
        if "hook" in unwrapped and "scenes" in unwrapped:
            return unwrapped

    # Alias rename
    out = dict(data)
    for alias in _HOOK_ALIASES[1:]:
        if alias in out and "hook" not in out:
            out["hook"] = out.pop(alias)
            break
    for alias in _SCENES_ALIASES[1:]:
        if alias in out and "scenes" not in out:
            out["scenes"] = out.pop(alias)
            break
    return out


def _normalize_and_validate(d: dict) -> None:
    """Accept reasonable variants from different models and normalize in place."""
    assert "hook" in d and "scenes" in d, (
        f"missing top-level fields (got keys: {list(d.keys())[:10]})"
    )
    h = d["hook"]
    # Some models put narration on the hook instead of "text"; same for image_prompt vs video_prompt.
    h.setdefault("text", h.get("narration") or h.get("caption") or "")
    h.setdefault("video_prompt", h.get("image_prompt") or "")
    h.setdefault("duration_s", 6.0)
    h.setdefault("caption", h.get("text", "")[:60])
    assert h["text"] and h["video_prompt"], f"hook missing text/video_prompt: keys={list(h.keys())}"

    for i, s in enumerate(d["scenes"]):
        s.setdefault("narration", s.get("text", ""))
        s.setdefault("caption", " ".join(s["narration"].split()[:6]) if s.get("narration") else "")
        s.setdefault("image_prompt", "")
        s.setdefault("duration_s", 5.0)
        assert s["narration"] and s["image_prompt"], f"scene {i} missing narration/image_prompt"

    total = float(h["duration_s"]) + sum(float(s["duration_s"]) for s in d["scenes"])
    d["total_duration_s"] = round(total, 2)
    d.setdefault("title", "")


def _strip_markdown_fence(raw: str) -> str:
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return raw


def _call_llm(client, system: str, user: str, temperature: float = 0.7,
              json_mode: bool = True) -> str:
    kwargs: dict = {
        "model": MODEL_SCRIPT,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
    }
    if json_mode:
        # OpenRouter forwards this when the provider supports it. If Gemini
        # ignores it the unwrap+retry path still catches the result.
        kwargs["response_format"] = {"type": "json_object"}
    resp = client.chat.completions.create(**kwargs)
    return resp.choices[0].message.content.strip()


def generate_script(article_md_path: Path, workdir: Path, conn, article_id: int) -> dict:
    md = article_md_path.read_text(encoding="utf-8")
    client = openrouter_client()

    system = SYSTEM_PROMPT.format(min_s=MIN_SECONDS, max_s=MAX_SECONDS)
    user_prompt = _script_user_prompt(md)
    print(f"  generating script with {MODEL_SCRIPT}...")

    last_raw = ""
    last_data: dict | None = None
    last_err: Exception | None = None

    for attempt in range(2):
        try:
            raw = _call_llm(client, system, user_prompt, temperature=0.7 if attempt == 0 else 0.2)
            last_raw = raw
            raw = _strip_markdown_fence(raw)
            data = json.loads(raw)
            data = _unwrap(data)
            last_data = data
            if "hook" in data and "duration_s" in data["hook"]:
                data["hook"]["duration_s"] = max(4.0, min(float(data["hook"]["duration_s"]), 8.0))
            _normalize_and_validate(data)
            break  # success
        except (json.JSONDecodeError, AssertionError, TypeError, KeyError) as e:
            last_err = e
            if attempt == 0:
                got_keys = list(last_data.keys())[:8] if isinstance(last_data, dict) else type(last_data).__name__
                print(f"  first attempt failed ({e}) — got top-level keys: {got_keys}; retrying with stricter prompt…")
                # Tighten: show the exact required shape AND ban wrappers/aliases
                user_prompt = (
                    "SOURCE ARTICLE (markdown):\n\n"
                    f"{md}\n\n"
                    "Return JSON with EXACTLY this top-level shape — no envelope key, "
                    "no aliases like 'intro' or 'segments':\n"
                    '{\n'
                    '  "title": "string",\n'
                    '  "hook":  {"text": "string", "video_prompt": "string", "duration_s": 5.5, "caption": "string"},\n'
                    '  "scenes": [\n'
                    '    {"narration": "string", "image_prompt": "string", "caption": "string", "duration_s": 5.0}\n'
                    "    // 5–7 of these\n"
                    "  ]\n"
                    "}\n"
                    "Top-level keys must be 'title', 'hook', 'scenes'. No wrapper object."
                )
                continue
            # Final failure — persist what we got for debugging
            (workdir / "script_raw.txt").write_text(last_raw, encoding="utf-8")
            if last_data is not None:
                (workdir / "script_raw.json").write_text(
                    json.dumps(last_data, indent=2), encoding="utf-8"
                )
            raise

    assert last_data is not None  # for type checker
    (workdir / "script_raw.json").write_text(json.dumps(last_data, indent=2), encoding="utf-8")
    script_path = workdir / "script.json"
    script_path.write_text(json.dumps(last_data, indent=2), encoding="utf-8")
    update_state(conn, article_id, scripted_at=now_utc(), script_path=str(script_path), script_error=None)
    print(f"  ✓ script: {len(last_data['scenes'])} scenes, total {last_data['total_duration_s']}s")
    return last_data
