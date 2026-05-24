"""
Crawl Live Science monthly archive pages and store discovered article links in SQLite.

Usage:
    uv run python archive_crawler.py --start 2019-01 --end 2019-03
    uv run python archive_crawler.py                # prompts interactively
"""

import argparse
import re
import sqlite3
import sys
from datetime import datetime, date, timezone
from pathlib import Path

import scrapy
from scrapy.crawler import CrawlerProcess

DB_PATH = Path(__file__).parent / "articles.db"

MONTH_NAMES = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS articles (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            url             TEXT NOT NULL UNIQUE,
            title           TEXT,
            published_date  TEXT,           -- ISO YYYY-MM-DD parsed from archive heading
            archive_year    INTEGER NOT NULL,
            archive_month   INTEGER NOT NULL,
            source_archive_url TEXT NOT NULL,
            discovered_at   TEXT NOT NULL,  -- ISO 8601 UTC
            status          TEXT NOT NULL DEFAULT 'pending',  -- pending|scraped|failed
            scraped_at      TEXT,
            retry_count     INTEGER NOT NULL DEFAULT 0,
            last_error      TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON articles(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_archive ON articles(archive_year, archive_month)")
    conn.commit()
    return conn


def month_range(start: tuple[int, int], end: tuple[int, int]):
    """Yield (year, month) pairs inclusive from start to end."""
    y, m = start
    ey, em = end
    while (y, m) <= (ey, em):
        yield y, m
        m += 1
        if m == 13:
            m = 1
            y += 1


def parse_yyyymm(s: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", s.strip())
    if not m:
        raise ValueError(f"Expected YYYY-MM, got {s!r}")
    y, mo = int(m.group(1)), int(m.group(2))
    if not (1 <= mo <= 12):
        raise ValueError(f"Month out of range: {mo}")
    return y, mo


def parse_day_heading(text: str) -> int | None:
    """E.g. 'January 31st' -> 31."""
    m = re.search(r"(\d{1,2})\s*(?:st|nd|rd|th)?", text)
    return int(m.group(1)) if m else None


class ArchiveSpider(scrapy.Spider):
    name = "archive"
    custom_settings = {
        "USER_AGENT": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "ROBOTSTXT_OBEY": False,
        "LOG_LEVEL": "ERROR",
        "CONCURRENT_REQUESTS": 4,
        "DOWNLOAD_DELAY": 0.5,
    }

    def __init__(self, months: list[tuple[int, int]], conn: sqlite3.Connection, **kw):
        super().__init__(**kw)
        self.months = months
        self.conn = conn
        self.inserted = 0
        self.skipped = 0

    async def start(self):
        for y, m in self.months:
            url = f"https://www.livescience.com/archive/{y}/{m:02d}"
            yield scrapy.Request(
                url,
                callback=self.parse_archive,
                cb_kwargs={"year": y, "month": m},
            )

    def parse_archive(self, response, year: int, month: int):
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        rows = []

        # Archive page structure (LiveScience):
        #   <ul class="archive__list">
        #     <li class="archive__item--heading">January 31st</li>
        #     <li><ul class="archive__list--article"><li><a href=...>title</a></li>...</ul></li>
        #     <li class="archive__item--heading">January 30th</li>
        #     <li><ul class="archive__list--article">...</ul></li>
        #     ...
        # Heading and article-list are sibling <li>s, so iterate the parent's children in order.
        items = response.css("ul.archive__list > li")
        current_day = None
        for li in items:
            classes = li.attrib.get("class", "")
            if "archive__item--heading" in classes:
                heading_text = " ".join(li.css("::text").getall()).strip()
                current_day = parse_day_heading(heading_text)
                continue
            # article-list block
            pub = None
            if current_day:
                try:
                    pub = date(year, month, current_day).isoformat()
                except ValueError:
                    pub = None
            for a in li.css("ul.archive__list--article > li > a"):
                href = a.attrib.get("href", "").strip()
                title = " ".join(a.css("::text").getall()).strip()
                if not href:
                    continue
                # Accept BOTH legacy (`/64655-purest-laser.html`) and modern
                # (`/space/space-exploration/<slug>`) URL formats. Anchors here
                # are already scoped to the per-day article list, so any
                # non-empty href is an article. Skip obvious nav fallbacks
                # (homepage `/`, anchors, mailto, javascript).
                if href.startswith(("#", "javascript:", "mailto:")) or href in ("/", ""):
                    continue
                rows.append((response.urljoin(href), title, pub))

        cur = self.conn.cursor()
        for url, title, pub in rows:
            cur.execute(
                """INSERT OR IGNORE INTO articles
                   (url, title, published_date, archive_year, archive_month,
                    source_archive_url, discovered_at, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')""",
                (url, title or None, pub, year, month, response.url, now),
            )
            if cur.rowcount:
                self.inserted += 1
            else:
                self.skipped += 1
        self.conn.commit()
        self.logger.info(
            f"[{year}-{month:02d}] found={len(rows)} inserted={self.inserted} skipped={self.skipped}"
        )
        print(f"[{year}-{month:02d}] found={len(rows)} inserted={self.inserted} skipped={self.skipped}")


def prompt_range() -> tuple[tuple[int, int], tuple[int, int]]:
    s = input("Start (YYYY-MM): ").strip()
    e = input("End   (YYYY-MM): ").strip()
    return parse_yyyymm(s), parse_yyyymm(e)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", help="Start year-month, e.g. 2019-01")
    ap.add_argument("--end", help="End year-month (inclusive), e.g. 2019-03")
    ap.add_argument("--db", default=str(DB_PATH), help="SQLite path (default: articles.db)")
    args = ap.parse_args()

    if args.start and args.end:
        start = parse_yyyymm(args.start)
        end = parse_yyyymm(args.end)
    elif args.start or args.end:
        ap.error("--start and --end must be provided together")
    else:
        start, end = prompt_range()

    if start > end:
        print(f"Error: start {start} is after end {end}", file=sys.stderr)
        sys.exit(1)

    months = list(month_range(start, end))
    print(f"Crawling {len(months)} archive page(s): {start[0]}-{start[1]:02d} ... {end[0]}-{end[1]:02d}")
    print(f"DB: {args.db}")

    conn = init_db(Path(args.db))

    process = CrawlerProcess()
    process.crawl(ArchiveSpider, months=months, conn=conn)
    process.start()

    total = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM articles WHERE status='pending'").fetchone()[0]
    print(f"\nDone. Total rows in DB: {total} (pending: {pending})")
    conn.close()


if __name__ == "__main__":
    main()
