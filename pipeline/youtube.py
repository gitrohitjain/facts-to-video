"""YouTube Shorts upload via the YouTube Data API v3.

OAuth model:
    - Web app uses the standard authorization-code flow with Google.
    - User clicks "Connect YouTube" in the UI → /auth/youtube redirects to Google
      → user grants the youtube.upload scope → Google redirects to
      /auth/youtube/callback?code=… → we exchange code for tokens and persist
      them to .youtube_token.json (gitignored).
    - Subsequent uploads reuse the saved refresh token automatically.

Setup once:
    1. Google Cloud Console → APIs & Services → Enable "YouTube Data API v3".
    2. Credentials → Create OAuth client ID (type: Web application).
    3. Authorized redirect URI: http://127.0.0.1:8000/auth/youtube/callback
       (override via YOUTUBE_REDIRECT_URI if you bind a different port).
    4. Copy the client ID + secret into .env as YOUTUBE_CLIENT_ID /
       YOUTUBE_CLIENT_SECRET.
    5. Click the "Connect YouTube" button in the web app once — the token is
       saved and reused thereafter.

Quota: a single upload costs ~1600 quota units. Default project quota is
10,000 units/day → roughly 6 uploads/day on a free tier.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from . import config
from .db import update_state, now_utc

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
SHORTS_CATEGORY_ID = "28"  # Science & Technology — works fine for Shorts

# PKCE state: google-auth-oauthlib auto-generates a code_verifier on the
# authorization request. The callback builds a fresh Flow instance, which would
# otherwise lose the verifier. Store it across the two requests, keyed by the
# OAuth `state` that Google echoes back to the callback.
_PENDING_PKCE: dict[str, str] = {}


def _client_config() -> dict:
    if not config.YOUTUBE_CLIENT_ID or not config.YOUTUBE_CLIENT_SECRET:
        raise RuntimeError(
            "YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET not set in .env. "
            "See pipeline/youtube.py docstring for setup instructions."
        )
    return {
        "web": {
            "client_id": config.YOUTUBE_CLIENT_ID,
            "client_secret": config.YOUTUBE_CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [config.YOUTUBE_REDIRECT_URI],
        }
    }


def is_authenticated() -> bool:
    return config.YOUTUBE_TOKEN_PATH.exists()


def build_flow() -> Flow:
    return Flow.from_client_config(
        _client_config(), scopes=SCOPES, redirect_uri=config.YOUTUBE_REDIRECT_URI
    )


def authorization_url() -> str:
    flow = build_flow()
    url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    # If PKCE is in play, persist the verifier so the callback (new Flow) can replay it.
    verifier = getattr(flow, "code_verifier", None)
    if verifier:
        _PENDING_PKCE[state] = verifier
    return url


def complete_auth(code: str, state: str | None = None) -> None:
    flow = build_flow()
    verifier = _PENDING_PKCE.pop(state, None) if state else None
    if verifier:
        flow.code_verifier = verifier
    flow.fetch_token(code=code)
    creds = flow.credentials
    config.YOUTUBE_TOKEN_PATH.write_text(creds.to_json())


def load_credentials() -> Credentials | None:
    if not config.YOUTUBE_TOKEN_PATH.exists():
        return None
    creds = Credentials.from_authorized_user_file(
        str(config.YOUTUBE_TOKEN_PATH), SCOPES
    )
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(GoogleRequest())
            config.YOUTUBE_TOKEN_PATH.write_text(creds.to_json())
        else:
            return None
    return creds


def _build_metadata(title: str, description: str, tags: list[str] | None,
                    privacy: str) -> dict:
    base_tags = ["shorts", "science", "facts"]
    all_tags = list(dict.fromkeys(base_tags + (tags or [])))
    # YouTube auto-detects Shorts from duration ≤ 60s + vertical aspect,
    # but #Shorts in title helps classification.
    short_title = title.strip()
    if "#Shorts" not in short_title and "#shorts" not in short_title:
        short_title = f"{short_title} #Shorts"
    return {
        "snippet": {
            "title": short_title[:100],         # 100 char cap
            "description": description[:4900],  # 5000 char cap
            "tags": all_tags[:15],
            "categoryId": SHORTS_CATEGORY_ID,
        },
        "status": {
            "privacyStatus": privacy,           # private | unlisted | public
            "selfDeclaredMadeForKids": False,
        },
    }


def upload_video(video_path: Path, title: str, description: str,
                 tags: list[str] | None = None,
                 privacy: str | None = None) -> tuple[str, str]:
    """Upload mp4. Returns (video_id, watch_url)."""
    if not video_path.exists():
        raise FileNotFoundError(video_path)
    creds = load_credentials()
    if not creds:
        raise RuntimeError(
            "YouTube is not connected. Click 'Connect YouTube' in the web app, "
            "or visit /auth/youtube while the server is running."
        )
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = _build_metadata(title, description, tags, privacy or config.YOUTUBE_PRIVACY)
    media = MediaFileUpload(str(video_path), mimetype="video/mp4",
                            resumable=True, chunksize=8 * 1024 * 1024)

    print(f"  uploading {video_path.name} ({video_path.stat().st_size:,} bytes) as Short…")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    last_progress = -1
    while response is None:
        try:
            status, response = request.next_chunk()
        except HttpError as e:
            raise RuntimeError(f"YouTube upload failed: HTTP {e.resp.status} — {e}")
        if status:
            pct = int(status.progress() * 100)
            if pct != last_progress:
                print(f"  upload progress: {pct}%")
                last_progress = pct

    video_id = response["id"]
    url = f"https://www.youtube.com/shorts/{video_id}"
    print(f"  ✓ uploaded: {url}")
    return video_id, url


def _parse_yt_error(e: HttpError) -> tuple[int, str, str]:
    """Pull (status, reason_code, message) out of a googleapiclient HttpError."""
    status = e.resp.status if e.resp is not None else 0
    reason_code = ""
    message = str(e)
    try:
        body = json.loads(e.content.decode() if isinstance(e.content, bytes) else e.content)
        errs = (body.get("error") or {}).get("errors") or []
        if errs:
            reason_code = errs[0].get("reason", "") or ""
            message = errs[0].get("message", "") or message
    except Exception:
        pass
    return status, reason_code, message


def set_custom_thumbnail(video_id: str, thumbnail_path: Path,
                         max_attempts: int = 4) -> None:
    """Attach a custom thumbnail to an already-uploaded video.

    Robust against the two issues that commonly cause thumbnails to silently
    "not show up":

    1. **Race condition**: YouTube returns 404 "videoNotFound" if `thumbnails.set`
       fires before the just-uploaded video is queryable. We retry with
       exponential backoff (1s, 3s, 7s, 15s — total ~26s budget).

    2. **`customThumbnailsNotEnabled` (HTTP 403)**: the channel hasn't been
       verified. We surface a clear, actionable error instead of swallowing it.

    On success we also fetch the video and log the actual thumbnail URLs so you
    can immediately verify the change. YouTube Studio may still cache the old
    thumbnail in its UI for a few minutes — the URL is the source of truth.
    """
    creds = load_credentials()
    if not creds:
        raise RuntimeError("YouTube is not connected.")
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    size = thumbnail_path.stat().st_size
    if size > 2 * 1024 * 1024:
        raise RuntimeError(
            f"Thumbnail too large for YouTube: {size:,} bytes (max 2 MB). "
            f"Re-encode {thumbnail_path} at lower JPEG quality."
        )
    print(f"  setting custom thumbnail: {thumbnail_path.name} ({size:,} bytes)")

    delays = [1, 3, 7, 15]  # seconds; len == max_attempts
    last_error: HttpError | None = None
    for attempt in range(max_attempts):
        media = MediaFileUpload(str(thumbnail_path), mimetype="image/jpeg")
        try:
            youtube.thumbnails().set(videoId=video_id, media_body=media).execute()
            break
        except HttpError as e:
            status, reason, msg = _parse_yt_error(e)
            last_error = e
            retriable = status in (404, 500, 503) or reason in (
                "videoNotFound", "backendError", "internalError",
            )
            print(f"  thumbnail set attempt {attempt+1}/{max_attempts} failed: "
                  f"HTTP {status} reason={reason!r} — {msg}")
            if reason in ("forbidden", "customThumbnailsNotEnabled",
                          "youtubeSignupRequired", "ineligibleAccount"):
                raise RuntimeError(
                    f"YouTube refused the custom thumbnail (HTTP {status}, {reason}). "
                    f"Most common cause: the channel isn't verified. Go to "
                    f"https://www.youtube.com/verify, complete phone verification, "
                    f"wait ~24h, then re-run `--stages upload` (or just call the "
                    f"thumbnail endpoint — the video is already uploaded)."
                ) from e
            if not retriable or attempt == max_attempts - 1:
                raise
            wait = delays[attempt]
            print(f"  retrying in {wait}s…")
            time.sleep(wait)
    else:
        raise RuntimeError(f"thumbnail set exhausted retries: {last_error}")

    # Verify by reading back the video's thumbnails
    try:
        v = youtube.videos().list(part="snippet", id=video_id).execute()
        items = v.get("items") or []
        if items:
            thumbs = (items[0].get("snippet") or {}).get("thumbnails") or {}
            best = thumbs.get("maxres") or thumbs.get("high") or thumbs.get("default") or {}
            url = best.get("url", "")
            if url:
                print(f"  ✓ thumbnail registered: {url}")
                # Heuristic: when a custom thumbnail is set, the URL usually
                # contains 'hqdefault_custom' or similar. Log warning if not.
                if "default" in url and "custom" not in url and "vi_webp" not in url:
                    print(f"  NOTE: YouTube may still be processing — Studio UI can take 2-10 min to refresh.")
    except HttpError as e:
        # Don't fail the whole upload over a verification fetch.
        print(f"  (couldn't verify thumbnail URL: {e})")


def upload_for_article(workdir: Path, metadata: dict, conn, article_id: int) -> tuple[str, str]:
    """Upload final.mp4 + write result back to pipeline_state. If a
    `thumbnail.jpg` exists in the workdir, attach it as the custom thumbnail."""
    video_path = workdir / "final.mp4"
    title = (metadata.get("title") or workdir.name).strip()
    src_url = metadata.get("url", "")
    desc = (metadata.get("description") or "").strip()
    # add catchy hastags for most searchability
    description = "#Science #Facts #Life #Fun #Career #Information #Inspiration\n\n"

    video_id, watch_url = upload_video(video_path, title, description)

    # Persist the upload row first — that way, even if the thumbnail step
    # later complains about channel verification, the video upload is
    # recorded and the UI can show the YouTube URL.
    update_state(
        conn, article_id,
        uploaded_at=now_utc(),
        youtube_video_id=video_id,
        youtube_url=watch_url,
        upload_error=None,
    )

    thumb_path = workdir / "thumbnail.jpg"
    if thumb_path.exists():
        # Brief delay: YouTube needs a moment to make a just-uploaded video
        # queryable. Without this, thumbnails.set tends to 404 once.
        time.sleep(2)
        try:
            set_custom_thumbnail(video_id, thumb_path)
            # IMPORTANT: by design, YouTube does NOT show custom thumbnails in
            # the vertical Shorts swipe feed (`/shorts/<id>`) — it picks a
            # frame from the video instead. The custom thumbnail DOES appear in
            # search, on your channel page, in Studio, and on the standard
            # watch page (`/watch?v=<id>`). Log both URLs so users can verify.
            print(
                f"  thumbnail will show in search results / channel page / Studio "
                f"and at the watch URL below — by design NOT in the /shorts/ feed:"
            )
            print(f"    watch:  https://www.youtube.com/watch?v={video_id}")
            print(f"    shorts: {watch_url}   (thumbnail intentionally hidden here)")
        except Exception as e:
            # Surface the failure into pipeline_state so the UI shows it,
            # but don't undo the successful video upload.
            print(f"  WARN: custom thumbnail not set — {e}")
            update_state(conn, article_id,
                         upload_error=f"video uploaded OK but thumbnail failed: {e}")
    return video_id, watch_url
