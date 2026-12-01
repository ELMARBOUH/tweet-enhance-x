import os
import sqlite3
import threading
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).with_name("bookmark_atlas.db")
IS_VERCEL = bool(os.getenv("VERCEL"))

DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or ""
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]

DB_PATH = Path(
    os.getenv(
        "BOOKMARK_ATLAS_DB_PATH",
        "/tmp/bookmark_atlas.db" if IS_VERCEL else str(DEFAULT_DB_PATH),
    )
)

_init_lock = threading.Lock()
_initialized = False


def is_persistent():
    """False when data lives in Vercel's temporary /tmp folder."""
    return USE_PG or not IS_VERCEL


class Connection:
    """Small wrapper so the same SQL (with ? placeholders) runs on SQLite and Postgres."""

    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        if USE_PG:
            import psycopg2.extras

            cursor = self.raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cursor.execute(sql.replace("?", "%s"), list(params))
            return cursor
        return self.raw.execute(sql, params)

    def executemany(self, sql, rows):
        if USE_PG:
            cursor = self.raw.cursor()
            cursor.executemany(sql.replace("?", "%s"), [list(row) for row in rows])
            return cursor
        return self.raw.executemany(sql, rows)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.raw.commit()
            else:
                self.raw.rollback()
        finally:
            self.raw.close()
        return False


def _connect():
    if USE_PG:
        import psycopg2

        return Connection(psycopg2.connect(DATABASE_URL, connect_timeout=10))
    raw = sqlite3.connect(DB_PATH, timeout=30)
    raw.row_factory = sqlite3.Row
    return Connection(raw)


def get_connection():
    if not _initialized:
        init_db()
    return _connect()


def _ensure_column(connection, table_name, column_name, definition):
    if USE_PG:
        connection.execute(
            f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {definition}"
        )
        return
    columns = {
        row["name"] for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    if column_name not in columns:
        connection.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")


def init_db():
    global _initialized
    with _init_lock:
        if _initialized:
            return
        id_column = "SERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
        statements = [
            """
            CREATE TABLE IF NOT EXISTS bookmarks (
                tweet_id TEXT PRIMARY KEY,
                screen_name TEXT NOT NULL,
                author_name TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT '',
                created_at_iso TEXT NOT NULL DEFAULT '',
                created_at_unix BIGINT NOT NULL DEFAULT 0,
                media_thumbnail TEXT NOT NULL DEFAULT '',
                media_type TEXT NOT NULL DEFAULT '',
                media_count INTEGER NOT NULL DEFAULT 0,
                media_url TEXT NOT NULL DEFAULT '',
                media_video_url TEXT NOT NULL DEFAULT '',
                link TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                is_favorite INTEGER NOT NULL DEFAULT 0,
                is_current INTEGER NOT NULL DEFAULT 1
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS bookmark_tags (
                tweet_id TEXT NOT NULL,
                tag TEXT NOT NULL,
                PRIMARY KEY (tweet_id, tag),
                FOREIGN KEY (tweet_id) REFERENCES bookmarks(tweet_id) ON DELETE CASCADE
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS fetch_runs (
                id {id_column},
                fetched_at TEXT NOT NULL,
                bookmark_count INTEGER NOT NULL,
                pages_scanned INTEGER NOT NULL,
                unique_authors INTEGER NOT NULL,
                account_key TEXT NOT NULL DEFAULT ''
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT ''
            )
            """,
        ]
        with _connect() as connection:
            for statement in statements:
                connection.execute(statement)
            _ensure_column(connection, "bookmarks", "media_url", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(connection, "bookmarks", "media_video_url", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(connection, "bookmarks", "is_favorite", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(connection, "fetch_runs", "account_key", "TEXT NOT NULL DEFAULT ''")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_bookmarks_created ON bookmarks (created_at_unix)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_bookmarks_seen ON bookmarks (last_seen_at)")
        _initialized = True


# ---------------------------------------------------------------- tags

def sanitize_tags(raw_tags):
    tags = []
    seen = set()

    if isinstance(raw_tags, str):
        candidates = raw_tags.split(",")
    elif isinstance(raw_tags, (list, tuple, set)):
        candidates = raw_tags
    else:
        candidates = []

    for candidate in candidates:
        tag = str(candidate).strip().lower().lstrip("#")[:50]
        if not tag or tag in seen:
            continue
        seen.add(tag)
        tags.append(tag)

    return tags[:30]


def _get_tags_map(connection, tweet_ids=None):
    if tweet_ids is not None and not tweet_ids:
        return {}

    tags_map = {}
    # Chunk the IN (...) list so large libraries stay under driver parameter limits.
    chunks = [None] if tweet_ids is None else [tweet_ids[i:i + 500] for i in range(0, len(tweet_ids), 500)]
    for chunk in chunks:
        query = "SELECT tweet_id, tag FROM bookmark_tags"
        params = []
        if chunk is not None:
            query += " WHERE tweet_id IN (" + ",".join("?" for _ in chunk) + ")"
            params.extend(chunk)
        query += " ORDER BY tag ASC"
        for row in connection.execute(query, params).fetchall():
            tags_map.setdefault(row["tweet_id"], []).append(row["tag"])
    return tags_map


def _row_to_bookmark(row, tags_map):
    return {
        "tweet_id": row["tweet_id"],
        "screen_name": row["screen_name"],
        "author_name": row["author_name"],
        "text": row["text"],
        "created_at": row["created_at"],
        "created_at_iso": row["created_at_iso"],
        "created_at_unix": row["created_at_unix"],
        "media_thumbnail": row["media_thumbnail"],
        "media_type": row["media_type"],
        "media_count": row["media_count"],
        "media_url": row["media_url"],
        "media_video_url": row["media_video_url"],
        "link": row["link"],
        "is_favorite": bool(row["is_favorite"]),
        "is_current": bool(row["is_current"]),
        "first_seen_at": row["first_seen_at"],
        "last_seen_at": row["last_seen_at"],
        "tags": tags_map.get(row["tweet_id"], []),
    }


# ------------------------------------------------------------ bookmarks

UPSERT_SQL = """
INSERT INTO bookmarks (
    tweet_id, screen_name, author_name, text, created_at, created_at_iso,
    created_at_unix, media_thumbnail, media_type, media_count, media_url,
    media_video_url, link, first_seen_at, last_seen_at, is_current
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
ON CONFLICT(tweet_id) DO UPDATE SET
    screen_name = excluded.screen_name,
    author_name = excluded.author_name,
    text = excluded.text,
    created_at = excluded.created_at,
    created_at_iso = excluded.created_at_iso,
    created_at_unix = excluded.created_at_unix,
    media_thumbnail = excluded.media_thumbnail,
    media_type = excluded.media_type,
    media_count = excluded.media_count,
    media_url = excluded.media_url,
    media_video_url = excluded.media_video_url,
    link = excluded.link,
    last_seen_at = excluded.last_seen_at,
    is_current = 1
"""


def save_bookmarks(bookmarks, stats, fetched_at, account_key="", scan_started_at=None, mark_missing=False):
    """Upsert fetched bookmarks.

    Existing rows are never flagged as removed unless mark_missing is True, which
    the caller sets only after a *complete* scan. Rows not seen since
    scan_started_at are then marked as no longer current.
    """
    rows = [
        [
            b["tweet_id"], b["screen_name"], b["author_name"], b["text"],
            b["created_at"], b["created_at_iso"], b["created_at_unix"],
            b["media_thumbnail"], b["media_type"], b["media_count"],
            b.get("media_url", ""), b.get("media_video_url", ""), b["link"],
            fetched_at, fetched_at,
        ]
        for b in bookmarks
    ]

    with get_connection() as connection:
        if rows:
            connection.executemany(UPSERT_SQL, rows)

        if mark_missing and scan_started_at:
            connection.execute(
                "UPDATE bookmarks SET is_current = 0 WHERE last_seen_at < ?",
                [scan_started_at],
            )

        connection.execute(
            "INSERT INTO fetch_runs (fetched_at, bookmark_count, pages_scanned, unique_authors, account_key) VALUES (?, ?, ?, ?, ?)",
            [fetched_at, len(bookmarks), stats["pages_scanned"], stats["unique_authors"], account_key],
        )


def _like(value):
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _build_filters(scope, query, tag, media_type, favorite_only):
    where = []
    params = []

    if scope == "current":
        where.append("bookmarks.is_current = 1")

    if favorite_only:
        where.append("bookmarks.is_favorite = 1")

    normalized_query = query.strip().lower()[:200]
    if normalized_query:
        like_value = _like(normalized_query)
        columns = ["screen_name", "author_name", "text", "link", "tweet_id"]
        where.append(
            "(" + " OR ".join(f"lower(bookmarks.{c}) LIKE ? ESCAPE '\\'" for c in columns) + ")"
        )
        params.extend([like_value] * len(columns))

    # Exact tag match. Comma-separated tags must all be present.
    for tag_value in sanitize_tags(tag):
        where.append(
            "EXISTS (SELECT 1 FROM bookmark_tags WHERE bookmark_tags.tweet_id = bookmarks.tweet_id AND bookmark_tags.tag = ?)"
        )
        params.append(tag_value)

    normalized_media_type = media_type.strip().lower()
    if normalized_media_type == "none":
        where.append("bookmarks.media_type = ''")
    elif normalized_media_type:
        where.append("lower(bookmarks.media_type) = ?")
        params.append(normalized_media_type)

    clause = (" WHERE " + " AND ".join(where)) if where else ""
    return clause, params


def count_bookmarks(scope="current", query="", tag="", media_type="", favorite_only=False):
    clause, params = _build_filters(scope, query, tag, media_type, favorite_only)
    with get_connection() as connection:
        return connection.execute(f"SELECT COUNT(*) AS count FROM bookmarks{clause}", params).fetchone()["count"]


def get_bookmarks(scope="current", query="", tag="", media_type="", favorite_only=False, limit=None, offset=0):
    clause, params = _build_filters(scope, query, tag, media_type, favorite_only)
    query_text = (
        f"SELECT * FROM bookmarks{clause} "
        "ORDER BY bookmarks.created_at_unix DESC, bookmarks.last_seen_at DESC, bookmarks.tweet_id DESC"
    )
    if limit is not None:
        query_text += " LIMIT ? OFFSET ?"
        params = params + [int(limit), max(int(offset), 0)]

    with get_connection() as connection:
        rows = connection.execute(query_text, params).fetchall()
        tags_map = _get_tags_map(connection, [row["tweet_id"] for row in rows])
        return [_row_to_bookmark(row, tags_map) for row in rows]


def get_known_tweet_ids():
    with get_connection() as connection:
        return {row["tweet_id"] for row in connection.execute("SELECT tweet_id FROM bookmarks").fetchall()}


def get_bookmark(tweet_id):
    with get_connection() as connection:
        row = connection.execute("SELECT * FROM bookmarks WHERE tweet_id = ?", [tweet_id]).fetchone()
        if row is None:
            return None
        tags_map = _get_tags_map(connection, [tweet_id])
        return _row_to_bookmark(row, tags_map)


def update_bookmark_tags(tweet_id, raw_tags):
    tags = sanitize_tags(raw_tags)

    with get_connection() as connection:
        exists = connection.execute("SELECT 1 AS x FROM bookmarks WHERE tweet_id = ?", [tweet_id]).fetchone()
        if exists is None:
            return None

        connection.execute("DELETE FROM bookmark_tags WHERE tweet_id = ?", [tweet_id])
        if tags:
            connection.executemany(
                "INSERT INTO bookmark_tags (tweet_id, tag) VALUES (?, ?)",
                [[tweet_id, tag] for tag in tags],
            )

    return get_bookmark(tweet_id)


def set_bookmark_favorite(tweet_id, is_favorite):
    with get_connection() as connection:
        exists = connection.execute("SELECT 1 AS x FROM bookmarks WHERE tweet_id = ?", [tweet_id]).fetchone()
        if exists is None:
            return None

        connection.execute(
            "UPDATE bookmarks SET is_favorite = ? WHERE tweet_id = ?",
            [1 if is_favorite else 0, tweet_id],
        )

    return get_bookmark(tweet_id)


def get_dashboard_stats():
    with get_connection() as connection:
        latest_run = connection.execute(
            "SELECT fetched_at, bookmark_count, pages_scanned, unique_authors, account_key FROM fetch_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        current_total = connection.execute("SELECT COUNT(*) AS count FROM bookmarks WHERE is_current = 1").fetchone()["count"]
        library_total = connection.execute("SELECT COUNT(*) AS count FROM bookmarks").fetchone()["count"]
        tagged_total = connection.execute("SELECT COUNT(DISTINCT tweet_id) AS count FROM bookmark_tags").fetchone()["count"]
        favorite_total = connection.execute("SELECT COUNT(*) AS count FROM bookmarks WHERE is_favorite = 1").fetchone()["count"]

    return {
        "current_total": current_total,
        "library_total": library_total,
        "tagged_total": tagged_total,
        "favorite_total": favorite_total,
        "fetched_at": latest_run["fetched_at"] if latest_run else None,
        "pages_scanned": latest_run["pages_scanned"] if latest_run else 0,
        "unique_authors": latest_run["unique_authors"] if latest_run else 0,
        "fetched_account_key": latest_run["account_key"] if latest_run else "",
    }


def has_cache():
    with get_connection() as connection:
        return connection.execute("SELECT 1 AS x FROM bookmarks LIMIT 1").fetchone() is not None


def has_current_bookmarks():
    with get_connection() as connection:
        return connection.execute("SELECT 1 AS x FROM bookmarks WHERE is_current = 1 LIMIT 1").fetchone() is not None


def get_latest_fetch_account_key():
    with get_connection() as connection:
        latest_run = connection.execute("SELECT account_key FROM fetch_runs ORDER BY id DESC LIMIT 1").fetchone()
        if latest_run is None:
            return ""
        return latest_run["account_key"] or ""


# ------------------------------------------- shared state (refresh status)

def get_meta(keys=None):
    with get_connection() as connection:
        rows = connection.execute("SELECT key, value FROM meta").fetchall()
    data = {row["key"]: row["value"] for row in rows}
    if keys is None:
        return data
    return {key: data.get(key, "") for key in keys}


def set_meta(values):
    with get_connection() as connection:
        for key, value in values.items():
            connection.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [key, str(value)],
            )


def acquire_refresh_lock(now_iso, stale_before_iso):
    """Atomically take the refresh lock. Locks older than stale_before_iso are taken over."""
    with get_connection() as connection:
        connection.execute(
            "INSERT INTO meta (key, value) VALUES ('refresh_lock', '') ON CONFLICT(key) DO NOTHING"
        )
        cursor = connection.execute(
            "UPDATE meta SET value = ? WHERE key = 'refresh_lock' AND (value = '' OR value < ?)",
            [now_iso, stale_before_iso],
        )
        return cursor.rowcount == 1


def release_refresh_lock():
    set_meta({"refresh_lock": ""})
