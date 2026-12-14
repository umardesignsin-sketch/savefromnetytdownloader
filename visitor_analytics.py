"""Live visitor counts for the /analytics dashboard, kept in Redis.

Each visitor is a daily HMAC of address and browser (see edge.visitor_hash),
never the address itself. Four hashes per UTC day hold first seen, last seen,
country and page views per visitor; they expire after three days.
"""

import time
from datetime import datetime, timezone

import store

LIVE_WINDOW_MS = 5 * 60_000
TTL = 2 * 86400  # privacy policy: visitor records are deleted after about two days


def _day(now_ms):
    return datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def record(visitor, country, kind, now_ms=None):
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    base = f"va:{_day(now_ms)}"
    commands = [
        ["HSETNX", f"{base}:first", visitor, now_ms],
        ["HSET", f"{base}:last", visitor, now_ms],
        ["HSET", f"{base}:country", visitor, country],
        ["HINCRBY", f"{base}:views", visitor, 1 if kind == "page" else 0],
    ]
    commands += [["EXPIRE", f"{base}:{name}", TTL] for name in ("first", "last", "country", "views")]
    store.get_store().pipeline(commands)


def _table(flat):
    flat = flat or []
    return dict(zip(flat[::2], flat[1::2]))


def stats(now_ms=None):
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    day = _day(now_ms)
    base = f"va:{day}"
    first, last, countries, views = (_table(result) for result in store.get_store().pipeline(
        [["HGETALL", f"{base}:{name}"] for name in ("first", "last", "country", "views")]))
    live_since = now_ms - LIVE_WINDOW_MS
    by_country, hours = {}, {}
    live_total = 0
    for visitor, first_seen in first.items():
        live = int(last.get(visitor, first_seen)) >= live_since
        live_total += live
        code = countries.get(visitor, "XX")
        entry = by_country.setdefault(code, {"country": code, "visitors": 0, "live": 0})
        entry["visitors"] += 1
        entry["live"] += live
        hour = datetime.fromtimestamp(int(first_seen) / 1000, timezone.utc).hour
        hours[hour] = hours.get(hour, 0) + 1
    return {
        "day": day,
        "generatedAt": datetime.fromtimestamp(now_ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "liveWindowMinutes": 5,
        "visitorsToday": len(first),
        "liveVisitors": live_total,
        "pageViewsToday": sum(int(value) for value in views.values()),
        "countries": sorted(by_country.values(), key=lambda item: -item["visitors"]),
        "hours": [{"hour": hour, "visitors": hours[hour]} for hour in sorted(hours)],
    }
