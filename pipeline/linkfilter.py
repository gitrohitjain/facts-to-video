"""Decide which links from a scraped article are worth fetching as context."""
from urllib.parse import urlparse

# Substring matches in URL → reject
URL_BLOCKLIST = (
    "/about-",
    "/contact",
    "/privacy",
    "/terms",
    "/newsletter",
    "/subscribe",
    "/advertise",
    "/affiliate",
    "/category/",
    "/topic/",
    "/tag/",
    "/author/",
    "#",
)

# Anchor-text exact matches (lowercase) → reject; usually publication name / nav
TEXT_BLOCKLIST = {
    "live science", "livescience", "home", "subscribe", "sign up", "click here",
    "read more", "here", "this article", "more", "next", "previous",
}


def is_homepage(url: str) -> bool:
    p = urlparse(url)
    return not p.path or p.path == "/" or p.path.endswith("/index.html")


def filter_link(url: str, text: str) -> tuple[bool, str | None]:
    """Return (keep, reason_if_dropped)."""
    if not url or not text:
        return False, "empty"
    if is_homepage(url):
        return False, "homepage"
    t = text.strip().lower()
    if t in TEXT_BLOCKLIST:
        return False, f"blocklisted anchor text {t!r}"
    u_low = url.lower()
    for token in URL_BLOCKLIST:
        if token in u_low:
            return False, f"url contains {token!r}"
    if len(t) < 2:
        return False, "anchor too short"
    return True, None
