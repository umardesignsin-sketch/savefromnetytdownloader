"""Shared state for Vercel Functions.

Function instances share no memory, so anything that must outlive a request
(paid passes, developer accounts, visitor counts, rate limits, aggregate
events) lives in Redis. Vercel's Upstash Redis integration provides
KV_REST_API_URL and KV_REST_API_TOKEN (UPSTASH_REDIS_REST_URL and
UPSTASH_REDIS_REST_TOKEN also work); the REST API needs only `requests`.

Without those variables, MemoryStore keeps the same data in this process: fine
for local development and tests, never for production. `persistent` tells the
features that must not run on a memory store.
"""

import contextlib
import json
import logging
import os
import secrets
import threading
import time


class StoreError(Exception):
    pass


class RedisStore:
    persistent = True

    def __init__(self, url, token):
        import requests

        self._requests = requests
        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"

    def _post(self, path, body):
        try:
            response = self.session.post(self.url + path, json=body, timeout=6)
            data = response.json()
        except (self._requests.RequestException, ValueError) as exc:
            raise StoreError("Redis is unreachable.") from exc
        if response.status_code != 200:
            raise StoreError(f"Redis returned HTTP {response.status_code}.")
        return data

    def command(self, *args):
        data = self._post("", [str(arg) for arg in args])
        if not isinstance(data, dict) or "error" in data:
            raise StoreError(str(data.get("error") if isinstance(data, dict) else data))
        return data.get("result")

    def pipeline(self, commands):
        data = self._post("/pipeline", [[str(arg) for arg in command] for command in commands])
        if not isinstance(data, list) or len(data) != len(commands):
            raise StoreError("Unexpected Redis pipeline response.")
        results = []
        for item in data:
            if not isinstance(item, dict) or "error" in item:
                raise StoreError(str(item))
            results.append(item.get("result"))
        return results


class MemoryStore:
    """The subset of Redis this site uses, for one process."""

    def __init__(self, persistent=False):
        # Tests pass persistent=True to exercise code that requires a shared store.
        self.persistent = persistent
        self._data = {}
        self._expires = {}
        self._lock = threading.RLock()

    def _alive(self, key):
        expires = self._expires.get(key)
        if expires is not None and expires <= time.time():
            self._data.pop(key, None)
            self._expires.pop(key, None)
        return key in self._data

    def _hash(self, key):
        if not self._alive(key):
            self._data[key] = {}
        return self._data[key]

    def command(self, *args):
        name, args = str(args[0]).upper(), [str(arg) for arg in args[1:]]
        with self._lock:
            if name == "GET":
                return self._data[args[0]] if self._alive(args[0]) else None
            if name == "SET":
                key, value, options = args[0], args[1], [a.upper() for a in args[2:]]
                if "NX" in options and self._alive(key):
                    return None
                self._data[key] = value
                self._expires.pop(key, None)
                for unit, scale in (("EX", 1), ("PX", 0.001)):
                    if unit in options:
                        self._expires[key] = time.time() + float(args[2 + options.index(unit) + 1]) * scale
                return "OK"
            if name == "DEL":
                removed = sum(1 for key in args if self._alive(key))
                for key in args:
                    self._data.pop(key, None)
                    self._expires.pop(key, None)
                return removed
            if name in ("INCR", "INCRBY"):
                key = args[0]
                value = int(self._data[key]) if self._alive(key) else 0
                value += int(args[1]) if name == "INCRBY" else 1
                self._data[key] = str(value)
                return value
            if name in ("EXPIRE", "PEXPIRE"):
                if not self._alive(args[0]):
                    return 0
                scale = 1 if name == "EXPIRE" else 0.001
                self._expires[args[0]] = time.time() + float(args[1]) * scale
                return 1
            if name == "HSET":
                table = self._hash(args[0])
                pairs = args[1:]
                added = 0
                for field, value in zip(pairs[::2], pairs[1::2]):
                    added += field not in table
                    table[field] = value
                return added
            if name == "HSETNX":
                table = self._hash(args[0])
                if args[1] in table:
                    return 0
                table[args[1]] = args[2]
                return 1
            if name == "HINCRBY":
                table = self._hash(args[0])
                table[args[1]] = str(int(table.get(args[1], 0)) + int(args[2]))
                return int(table[args[1]])
            if name == "HGETALL":
                if not self._alive(args[0]):
                    return []
                return [item for pair in self._data[args[0]].items() for item in pair]
            if name == "EVAL_RELEASE":  # compare-and-delete used by lock()
                if self._alive(args[0]) and self._data[args[0]] == args[1]:
                    self._data.pop(args[0], None)
                    return 1
                return 0
        raise StoreError(f"Unsupported command {name}")

    def pipeline(self, commands):
        return [self.command(*command) for command in commands]


_RELEASE = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    with _store_lock:
        if _store is None:
            url = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
            token = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
            _store = RedisStore(url, token) if url and token else MemoryStore()
        return _store


def set_store(store):
    """Replace the store (tests)."""
    global _store
    with _store_lock:
        _store = store


def get_json(key):
    raw = get_store().command("GET", key)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def set_json(key, value, ttl_seconds=None, only_new=False):
    args = ["SET", key, json.dumps(value, separators=(",", ":"))]
    if only_new:
        args.append("NX")
    if ttl_seconds:
        args += ["EX", int(ttl_seconds)]
    return get_store().command(*args) == "OK"


@contextlib.contextmanager
def lock(key, wait=5.0, hold_ms=15000):
    """Serialize read-modify-write updates of one record across instances."""
    store = get_store()
    name = f"lock:{key}"
    token = secrets.token_hex(16)
    deadline = time.monotonic() + wait
    while store.command("SET", name, token, "NX", "PX", hold_ms) != "OK":
        if time.monotonic() > deadline:
            raise StoreError("The record is busy.")
        time.sleep(0.05)
    try:
        yield
    finally:
        try:
            if isinstance(store, MemoryStore):
                store.command("EVAL_RELEASE", name, token)
            else:
                store.command("EVAL", _RELEASE, 1, name, token)
        except StoreError:
            logging.warning("Could not release %s; it expires on its own.", name)


def rate_limit(name, key, limit, period=60):
    """Fixed-window limit shared by all instances. Fails open if Redis is down."""
    window = int(time.time() // period)
    redis_key = f"rl:{name}:{key}:{window}"
    try:
        count, _ = get_store().pipeline([["INCR", redis_key], ["EXPIRE", redis_key, period + 5]])
    except StoreError:
        logging.warning("Rate limit store unavailable; allowing %s", name)
        return True
    return int(count) <= limit
