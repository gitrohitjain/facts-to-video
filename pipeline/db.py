"""SQLite schema + helpers shared by archive crawler and pipeline."""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import DB_PATH


SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    url             TEXT NOT NULL UNIQUE,
    title           TEXT,
    published_date  TEXT,
    archive_year    INTEGER NOT NULL,
    archive_month   INTEGER NOT NULL,
    source_archive_url TEXT NOT NULL,
    discovered_at   TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    scraped_at      TEXT,
    retry_count     INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT
);
CREATE INDEX IF NOT EXISTS idx_status ON articles(status);
CREATE INDEX IF NOT EXISTS idx_archive ON articles(archive_year, archive_month);

CREATE TABLE IF NOT EXISTS pipeline_state (
    article_id          INTEGER PRIMARY KEY REFERENCES articles(id) ON DELETE CASCADE,
    slug                TEXT NOT NULL UNIQUE,
    workdir             TEXT NOT NULL,

    fetched_at          TEXT,
    markdown_path       TEXT,
    metadata_path       TEXT,
    fetch_error         TEXT,

    scripted_at         TEXT,
    script_path         TEXT,
    script_error        TEXT,

    images_at           TEXT,
    images_dir          TEXT,
    image_count         INTEGER,
    images_error        TEXT,

    voiced_at           TEXT,
    audio_path          TEXT,
    captions_path       TEXT,
    voice_error         TEXT,

    opener_at           TEXT,
    opener_path         TEXT,
    opener_error        TEXT,

    assembled_at        TEXT,
    final_video_path    TEXT,
    assemble_error      TEXT,

    thumbnail_at        TEXT,
    thumbnail_path      TEXT,
    thumbnail_error     TEXT,

    uploaded_at         TEXT,
    youtube_video_id    TEXT,
    youtube_url         TEXT,
    upload_error        TEXT,

    last_failure_at     TEXT,        -- most recent stage failure (for sort/issues)
    last_failed_stage   TEXT,

    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS article_links (
    article_id      INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    url             TEXT NOT NULL,
    anchor_text     TEXT,
    is_used         INTEGER NOT NULL DEFAULT 1,
    filter_reason   TEXT,
    summary         TEXT,
    fetched_at      TEXT,
    PRIMARY KEY (article_id, url)
);
"""


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


_NEW_COLUMNS: tuple[tuple[str, str, str], ...] = (
    # (table, column, type) — added to old DBs created before the column existed
    ("pipeline_state", "uploaded_at", "TEXT"),
    ("pipeline_state", "youtube_video_id", "TEXT"),
    ("pipeline_state", "youtube_url", "TEXT"),
    ("pipeline_state", "upload_error", "TEXT"),
    ("pipeline_state", "thumbnail_at", "TEXT"),
    ("pipeline_state", "thumbnail_path", "TEXT"),
    ("pipeline_state", "thumbnail_error", "TEXT"),
    ("pipeline_state", "last_failure_at", "TEXT"),
    ("pipeline_state", "last_failed_stage", "TEXT"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    for table, col, typ in _NEW_COLUMNS:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        except sqlite3.OperationalError:
            pass  # column already exists
    conn.commit()


def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


@contextmanager
def get_conn(db_path: Path = DB_PATH):
    conn = init_db(db_path)
    try:
        yield conn
    finally:
        conn.close()


def upsert_article(conn: sqlite3.Connection, url: str, title: str | None = None) -> int:
    """Insert a standalone article (e.g. from --url, not via archive crawl) and return its id."""
    cur = conn.cursor()
    cur.execute("SELECT id FROM articles WHERE url=?", (url,))
    row = cur.fetchone()
    if row:
        return row[0]
    cur.execute(
        """INSERT INTO articles (url, title, archive_year, archive_month,
                                 source_archive_url, discovered_at, status)
           VALUES (?, ?, 0, 0, '', ?, 'pending')""",
        (url, title, now_utc()),
    )
    conn.commit()
    return cur.lastrowid


def ensure_pipeline_row(conn: sqlite3.Connection, article_id: int, slug: str, workdir: Path) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO pipeline_state (article_id, slug, workdir, updated_at)
           VALUES (?, ?, ?, ?)""",
        (article_id, slug, str(workdir), now_utc()),
    )
    conn.commit()


def update_state(conn: sqlite3.Connection, article_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = now_utc()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(
        f"UPDATE pipeline_state SET {cols} WHERE article_id=?",
        (*fields.values(), article_id),
    )
    conn.commit()


def get_state(conn: sqlite3.Connection, article_id: int) -> dict | None:
    conn.row_factory = sqlite3.Row
    cur = conn.execute("SELECT * FROM pipeline_state WHERE article_id=?", (article_id,))
    row = cur.fetchone()
    conn.row_factory = None
    return dict(row) if row else None


def record_link(conn: sqlite3.Connection, article_id: int, url: str, anchor_text: str,
                is_used: bool, filter_reason: str | None = None,
                summary: str | None = None) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO article_links
           (article_id, url, anchor_text, is_used, filter_reason, summary, fetched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (article_id, url, anchor_text, 1 if is_used else 0, filter_reason, summary,
         now_utc() if summary else None),
    )
    conn.commit()
