"""Anonymous aggregate events.

With Redis configured (Vercel), each event increments a daily counter shared by
all instances; counters expire after 120 days. Without Redis (local runs),
events go to a SQLite file. Event names, platforms, tool slugs and formats are
allowlisted, so no URL or other visitor data is stored.
"""

import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import store
from config import DB_PATH

PLATFORMS = ("youtube", "instagram", "tiktok", "facebook", "pinterest", "reddit", "threads", "dailymotion", "universal", "unknown")
FORMATS = ("mp3", "mp4", "m4a", "webm", "jpg", "jpeg", "png", "gif", "webp", "heic", "unknown", "")
RETENTION_DAYS = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,
    platform TEXT NOT NULL,
    tool_slug TEXT NOT NULL,
    format TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at DESC);
"""


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    try:
        with get_db() as conn:
            conn.executescript(SCHEMA)
    except sqlite3.Error:
        logging.exception("Could not prepare the local events database")


def _clean(event, platform, tool_slug, file_format):
    event = event if isinstance(event, str) and re.fullmatch(r"[a-z_]{1,40}", event) else "unknown"
    platform = platform if platform in PLATFORMS else "unknown"
    tool_slug = tool_slug if isinstance(tool_slug, str) and re.fullmatch(r"[a-z0-9-]{1,60}", tool_slug) else "unknown"
    file_format = str(file_format or "").lower()
    return event, platform, tool_slug, file_format if file_format in FORMATS else "unknown"


def _day(offset=0):
    return (datetime.now(timezone.utc) - timedelta(days=offset)).strftime("%Y-%m-%d")


def record_event(event, platform, tool_slug, file_format=None):
    """Count one event. Never raises: analytics must not break a request."""
    event, platform, tool_slug, file_format = _clean(event, platform, tool_slug, file_format)
    shared = store.get_store()
    try:
        if shared.persistent:
            key = f"ev:{_day()}"
            shared.pipeline([["HINCRBY", key, f"{event}|{platform}|{tool_slug}|{file_format}", 1],
                             ["EXPIRE", key, RETENTION_DAYS * 86400]])
            return
        with get_db() as conn:
            conn.execute("INSERT INTO events (event, platform, tool_slug, format) VALUES (?, ?, ?, ?)",
                         (event, platform, tool_slug, file_format))
    except (store.StoreError, sqlite3.Error):
        logging.warning("Could not record the %s event", event)


def _rows(days):
    shared = store.get_store()
    if shared.persistent:
        counts = shared.pipeline([["HGETALL", f"ev:{_day(offset)}"] for offset in range(days)])
        for flat in counts:
            flat = flat or []
            for field, count in zip(flat[::2], flat[1::2]):
                parts = field.split("|")
                if len(parts) == 4:
                    yield (*parts, int(count))
        return
    with get_db() as conn:
        for row in conn.execute(
                "SELECT event, platform, tool_slug, COALESCE(format, ''), COUNT(*) FROM events "
                "WHERE created_at >= datetime('now', ?) GROUP BY 1, 2, 3, 4", (f"-{days} days",)):
            yield tuple(row)


def metrics(days=30):
    by_event, by_platform, by_tool = {}, {}, {}
    for event, platform, tool_slug, _format, count in _rows(days):
        by_event[event] = by_event.get(event, 0) + count
        if event == "download_completed":
            by_platform[platform] = by_platform.get(platform, 0) + count
            by_tool[tool_slug] = by_tool.get(tool_slug, 0) + count

    def ranked(values, name):
        return [{name: key, "count": value} for key, value in sorted(values.items(), key=lambda item: -item[1])]

    return {"days": days,
            "total_downloads": by_event.get("download_completed", 0),
            "failed_downloads": by_event.get("download_failed", 0),
            "downloads_by_platform": ranked(by_platform, "platform"),
            "downloads_by_tool": ranked(by_tool, "tool_slug"),
            "events": ranked(by_event, "event"),
            "errors": [{"event": name, "count": by_event[name]}
                       for name in ("analysis_failed", "processing_failed", "rate_limited") if name in by_event]}
