"""Fetch article + linked-context, build per-article markdown + metadata.

Strategy:
  1. Scrape the main article with Scrapy (CSS selectors + LLM cleanup).
  2. Extract hyperlinks from the article body.
  3. Filter out generic / nav links (linkfilter.filter_link).
  4. For each kept link, fetch with httpx + trafilatura (cheap, no LLM call) and
     keep a short summary (first ~600 chars of clean body).
  5. Assemble article.md (main article first, "Background context" section after)
     and metadata.json.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import httpx
import trafilatura
from openai import OpenAI

from .config import (
    USER_AGENT, MODEL_CLEANUP, openrouter_client, article_workdir, slugify,
)
from .db import (
    update_state, ensure_pipeline_row, record_link, now_utc, upsert_article,
)
from .linkfilter import filter_link

CONTEXT_LINK_MAX_CHARS = 800
MAX_LINKS_FETCHED = 8


def _fetch_html(url: str) -> str | None:
    try:
        r = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True)
        if r.status_code == 200:
            return r.text
    except Exception as e:
        print(f"  ! fetch failed {url}: {e}", file=sys.stderr)
    return None


def _trafilatura_extract(html: str, url: str) -> dict:
    extracted = trafilatura.extract(
        html, url=url, output_format="json", with_metadata=True,
        include_links=True, include_comments=False, favor_precision=True,
    )
    if not extracted:
        return {}
    return json.loads(extracted)


def _llm_clean(client: OpenAI, model: str, raw: str) -> str:
    system = (
        "You clean scraped news-article text. Return ONLY the article's main body prose. "
        "Remove: affiliate disclosures, newsletter signups, ads, related-article boxes, "
        "author bios, social-share prompts, cookie notices, image captions/credits, "
        "and any boilerplate. Preserve paragraph breaks. Do NOT summarize or paraphrase — "
        "return the original sentences verbatim, filtered."
    )
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": raw}],
        temperature=0,
    )
    return resp.choices[0].message.content.strip()


def _extract_links_from_html(html: str, base_url: str) -> list[dict]:
    """Pull anchor text + absolute href from <p> tags in the main article container."""
    from parsel import Selector
    sel = Selector(text=html)
    body_sel = sel.css("#article-body, .news-article, article") or sel
    out = []
    seen = set()
    for a in body_sel.css("p a"):
        href = (a.attrib.get("href") or "").strip()
        text = " ".join(a.css("::text").getall()).strip()
        if not href or not text:
            continue
        absolute = str(httpx.URL(base_url).join(href))
        key = (text, absolute)
        if key in seen:
            continue
        seen.add(key)
        out.append({"text": text, "url": absolute})
    return out


def fetch_article(url: str, conn, article_id: int | None = None) -> dict:
    """Run the full fetch stage for one article. Returns metadata dict."""
    client = openrouter_client()

    html = _fetch_html(url)
    if not html:
        raise RuntimeError(f"Could not fetch {url}")

    extracted = _trafilatura_extract(html, url)
    title = (extracted.get("title") or "").strip()
    author = (extracted.get("author") or "").strip()
    published = (extracted.get("date") or "").strip()
    description = (extracted.get("description") or "").strip()
    raw_body = (extracted.get("text") or "").strip()

    if not raw_body:
        raise RuntimeError(f"Empty body extracted from {url}")

    print(f"  cleaning body with LLM ({MODEL_CLEANUP})...")
    body = _llm_clean(client, MODEL_CLEANUP, raw_body)

    slug = slugify(url)
    workdir = article_workdir(slug)

    if article_id is None:
        article_id = upsert_article(conn, url, title)
    ensure_pipeline_row(conn, article_id, slug, workdir)

    # Links
    raw_links = _extract_links_from_html(html, url)
    kept_links = []
    for link in raw_links:
        keep, reason = filter_link(link["url"], link["text"])
        record_link(conn, article_id, link["url"], link["text"], keep, reason)
        if keep:
            kept_links.append(link)

    # Fetch context summaries for kept links (capped)
    context_sections = []
    for link in kept_links[:MAX_LINKS_FETCHED]:
        print(f"  context: {link['text']!r} -> {link['url']}")
        sub_html = _fetch_html(link["url"])
        if not sub_html:
            continue
        sub_text = trafilatura.extract(
            sub_html, url=link["url"], include_comments=False, favor_precision=True
        ) or ""
        sub_text = re.sub(r"\s+", " ", sub_text).strip()
        if not sub_text:
            continue
        summary = sub_text[:CONTEXT_LINK_MAX_CHARS].rstrip() + ("…" if len(sub_text) > CONTEXT_LINK_MAX_CHARS else "")
        record_link(conn, article_id, link["url"], link["text"], True, None, summary)
        context_sections.append({"text": link["text"], "url": link["url"], "summary": summary})

    # Build markdown
    md_parts = [
        f"# {title}",
        "",
        f"- **URL:** {url}",
    ]
    if author:
        md_parts.append(f"- **Author:** {author}")
    if published:
        md_parts.append(f"- **Published:** {published}")
    if description:
        md_parts += ["", f"> {description}"]
    md_parts += ["", "## Article", "", body]

    if context_sections:
        md_parts += ["", "## Background context (linked references)", ""]
        for c in context_sections:
            md_parts += [f"### {c['text']}", f"_{c['url']}_", "", c["summary"], ""]

    md_path = workdir / "article.md"
    md_path.write_text("\n".join(md_parts), encoding="utf-8")

    metadata = {
        "article_id": article_id,
        "url": url,
        "slug": slug,
        "title": title,
        "author": author,
        "published": published,
        "description": description,
        "body_chars": len(body),
        "kept_links": kept_links,
        "context_links_used": [c["url"] for c in context_sections],
    }
    meta_path = workdir / "metadata.json"
    meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    update_state(
        conn, article_id,
        fetched_at=now_utc(),
        markdown_path=str(md_path),
        metadata_path=str(meta_path),
        fetch_error=None,
    )

    print(f"  ✓ wrote {md_path} ({len(body)} chars body, {len(context_sections)} context links)")
    return metadata
