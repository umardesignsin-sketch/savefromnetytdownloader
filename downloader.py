"""Prepare one download inside its request and stream it back.

A Vercel Function has no background worker and no disk shared with other
instances, so the old "start a job, poll it, fetch the file later" flow cannot
work there. /api/download instead prepares the file during the request and
answers with one streamed response:

    {"status": "downloading", "percent": 41.0, ...}\\n   progress, repeated
    {"status": "done", "filename": "...", "size": N, "mime": "..."}\\n
    <exactly N bytes of the finished file>

or, when preparation fails, a final {"status": "error", "error": "..."} line.
The browser shows the progress, collects the bytes and saves them under the
given name. The temporary folder is deleted when the response ends.
"""

import importlib.util
import ipaddress
import json
import logging
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

import binaries
from config import MAX_CONCURRENT_JOBS, QUEUE_WAIT, WORK_DIR, youtube_proxy_args
from limits import DOWNLOAD_BYTES, DOWNLOAD_MB, DOWNLOAD_PREPARE_TIMEOUT

_slots = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)
CHUNK = 256 * 1024
HEARTBEAT = 4.0

# yt-dlp progress line, e.g.
# [download]  42.7% of ~103.55MiB at  4.21MiB/s ETA 00:14
_PROGRESS = re.compile(
    r"\[download\]\s+(?P<pct>\d{1,3}(?:\.\d+)?)%"
    r"(?:\s+of\s+~?\s*(?P<total>[\d.]+\w+))?"
    r"(?:\s+at\s+(?P<speed>[\d.]+\w+/s|Unknown\s+\w+))?"
    r"(?:\s+ETA\s+(?P<eta>[\d:]+|Unknown))?"
)
_TITLE = re.compile(r"^__TITLE__ (.*)$")

MIME_TYPES = {
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime", "mkv": "video/x-matroska",
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "opus": "audio/ogg", "ogg": "audio/ogg",
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp",
}

# Map raw yt-dlp stderr to something a human can act on.
_ERROR_HINTS = [
    ("private video", "This video is private."),
    ("members-only", "This video is for channel members only."),
    ("video unavailable", "This video is unavailable or has been removed."),
    ("has been removed", "This video has been removed."),
    ("account associated with this video has been terminated",
     "The uploader's account was terminated."),
    ("confirm your age", "This video is age-restricted and cannot be downloaded anonymously."),
    ("age-restricted", "This video is age-restricted and cannot be downloaded anonymously."),
    ("sign in to confirm", "YouTube is asking this server to sign in (bot check or age gate)."),
    ("not available in your country", "This video is geo-blocked for this server's region."),
    ("is not a valid url", "That doesn't look like a valid video URL."),
    ("unsupported url", "That URL isn't supported."),
    ("requested format is not available",
     "The selected quality isn't available for this video. Analyze the link again."),
    ("live event will begin", "This is an upcoming live stream and hasn't started yet."),
    ("larger than max-filesize", f"This file is larger than the {DOWNLOAD_MB} MB limit. Choose a smaller option."),
    ("file is larger than max", f"This file is larger than the {DOWNLOAD_MB} MB limit. Choose a smaller option."),
]


def friendly_error(stderr):
    low = (stderr or "").lower()
    for needle, message in _ERROR_HINTS:
        if needle in low:
            return message
    # Fall back to the last ERROR: line yt-dlp emitted.
    for line in reversed((stderr or "").splitlines()):
        if line.strip().startswith("ERROR:"):
            return re.sub(r"https?://\S+", "<link>", line.strip()[6:].strip())[:300] or "Download failed."
    return "Download failed. Check the URL and try again."


def ytdlp_available():
    return bool(os.environ.get("YTDLP_BIN")) or importlib.util.find_spec("yt_dlp") is not None


def _command(url, spec, out_dir):
    if spec.get("engine") == "gallery-dl":
        index = int(spec["index"])
        return [*binaries.gallery_dl(), "--config-ignore", "--no-input", "--filesize-max", f"{DOWNLOAD_MB}M",
                "--range", f"{index}-{index}", "--directory", out_dir, "--", url]
    options = ["-f", spec["selector"]]
    if spec.get("convert_mp3"):
        options += ["-x", "--audio-format", "mp3"]
    elif spec.get("extension") in ("mp4", "webm"):
        options += ["--merge-output-format", spec["extension"]]
    return [
        *binaries.ytdlp(),
        "--ignore-config",
        "--use-extractors", "default,-generic",
        "--newline",                 # one progress update per line
        "--no-playlist",
        "--max-filesize", f"{DOWNLOAD_MB}M",
        *binaries.ytdlp_tool_args(),
        "--no-color",
        "--restrict-filenames",
        "--no-warnings",
        "--progress",
        "--print", "before_dl:__TITLE__ %(title)s",
        "-o", os.path.join(out_dir, "%(title).120B.%(ext)s"),
        *options,
        *youtube_proxy_args(url),
        "--",
        url,
    ]


def _kill(proc):
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except Exception:  # noqa: BLE001 - the process may already be gone
        pass


def _finished_file(out_dir):
    files = [os.path.join(root, name) for root, _, names in os.walk(out_dir)
             for name in names if not name.endswith((".part", ".ytdl", ".json"))]
    # A merge can leave fragments behind; the finished file is the largest one.
    return max(files, key=os.path.getsize) if files else None


def prepare(url, spec, out_dir, timeout=DOWNLOAD_PREPARE_TIMEOUT):
    """Download into out_dir, yielding progress; end with a done or error event."""
    if spec.get("engine") == "threads":
        yield from _prepare_threads(spec, out_dir, timeout)
        return
    state = {"status": "downloading", "stage": "Starting", "percent": 0.0,
             "speed": None, "eta": None, "title": None}
    yield dict(state)
    try:
        proc = subprocess.Popen(
            _command(url, spec, out_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=binaries.subprocess_env(),
            # New process group so a timeout kills ffmpeg children too (POSIX).
            start_new_session=(os.name != "nt"))
    except OSError:
        logging.exception("Could not start the extractor")
        yield {"status": "error", "error": "The media extractor is unavailable. Please try later."}
        return
    lines = queue.Queue()
    stderr_lines = []

    def pump_stdout():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    def pump_stderr():
        for line in proc.stderr:
            if len(stderr_lines) < 400:
                stderr_lines.append(line.rstrip())

    readers = [threading.Thread(target=pump_stdout, daemon=True), threading.Thread(target=pump_stderr, daemon=True)]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + timeout
    last_sent = 0.0
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill(proc)
                yield {"status": "error", "error": "Preparing this file took too long. Choose a shorter or smaller option."}
                return
            try:
                line = lines.get(timeout=min(HEARTBEAT, remaining))
            except queue.Empty:
                yield dict(state)  # keeps the connection visibly alive
                last_sent = time.monotonic()
                continue
            if line is None:
                break
            line = line.strip()
            title = _TITLE.match(line)
            match = _PROGRESS.search(line)
            if title:
                state["title"] = title.group(1).strip()[:180]
            elif match:
                state.update(percent=min(100.0, float(match.group("pct"))), speed=match.group("speed"),
                             eta=match.group("eta"), stage="Downloading")
            elif line.startswith(("[Merger]", "[VideoConvertor]")):
                state.update(stage="Merging", percent=99.0)
            elif line.startswith("[ExtractAudio]"):
                state.update(stage="Extracting audio", percent=99.0)
            else:
                continue
            if time.monotonic() - last_sent >= 0.5:
                yield dict(state)
                last_sent = time.monotonic()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            _kill(proc)
        for reader in readers:
            reader.join(timeout=5)
        stderr = "\n".join(stderr_lines)
        if proc.returncode != 0:
            yield {"status": "error", "error": friendly_error(stderr)}
            return
        selected = _finished_file(out_dir)
        if not selected:
            yield {"status": "error", "error": friendly_error(stderr)}
            return
        size = os.path.getsize(selected)
        if size > DOWNLOAD_BYTES:
            yield {"status": "error", "error": f"The finished file exceeds the {DOWNLOAD_MB} MB limit."}
            return
        yield {"status": "done", "path": selected, "size": size, "title": state["title"]}
    finally:
        if proc.poll() is None:
            _kill(proc)


def _prepare_threads(spec, out_dir, timeout):
    import requests

    media_url = spec["media_url"]
    host = (urlsplit(media_url).hostname or "").lower()
    if not (host.endswith(".cdninstagram.com") or host.endswith(".fbcdn.net")):
        yield {"status": "error", "error": "The source video URL is unavailable."}
        return
    response = None
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
            yield {"status": "error", "error": "The source video address is invalid."}
            return
        response = requests.get(media_url, stream=True, timeout=(8, 30), allow_redirects=False)
        if response.status_code != 200:
            yield {"status": "error", "error": "The source video is no longer available."}
            return
        if not response.headers.get("Content-Type", "").lower().startswith("video/mp4"):
            yield {"status": "error", "error": "The source did not return an MP4 video."}
            return
        expected = int(response.headers.get("Content-Length") or 0)
        path = os.path.join(out_dir, "threads-video.mp4")
        total = 0
        last_sent = 0.0
        deadline = time.monotonic() + timeout
        with open(path, "wb") as output:
            for chunk in response.iter_content(CHUNK):
                if time.monotonic() > deadline:
                    yield {"status": "error", "error": "Download timed out."}
                    return
                total += len(chunk)
                if total > DOWNLOAD_BYTES:
                    yield {"status": "error", "error": f"The file exceeds the {DOWNLOAD_MB} MB limit."}
                    return
                output.write(chunk)
                if time.monotonic() - last_sent >= 0.5:
                    last_sent = time.monotonic()
                    yield {"status": "downloading", "stage": "Downloading", "speed": None, "eta": None,
                           "title": None, "percent": round(100 * total / expected, 1) if expected else 0.0}
        if not total:
            yield {"status": "error", "error": "The source returned an empty video."}
            return
        yield {"status": "done", "path": path, "size": total, "title": None}
    except (OSError, requests.RequestException):
        yield {"status": "error", "error": "The source video could not be transferred."}
    finally:
        if response is not None:
            response.close()


def _line(data):
    return (json.dumps(data, separators=(",", ":")) + "\n").encode()


def _download_name(path, title, extension):
    name = os.path.basename(path)
    name = re.sub(r"[\x00-\x1f\x7f\"\\/]", "", name).strip() or f"savefromnet.{extension or 'bin'}"
    return name[-150:]


def stream(url, spec, on_complete=None):
    """Yield the bytes of one /api/download response (see the module docstring)."""
    if not _slots.acquire(timeout=QUEUE_WAIT):
        yield _line({"status": "error", "code": "busy", "error": "The server is busy. Please try again shortly."})
        return
    holding = True
    work = None
    try:
        work = tempfile.mkdtemp(prefix="dl-", dir=WORK_DIR)
        done = None
        try:
            for event in prepare(url, spec, work):
                if event["status"] == "done":
                    done = event
                    break
                yield _line(event)
                if event["status"] == "error":
                    return
        except Exception:  # noqa: BLE001 - details stay in the log, the browser gets a clear line
            logging.exception("Download preparation failed")
            yield _line({"status": "error", "error": "A server error interrupted this download. Please try again."})
            return
        if not done:
            yield _line({"status": "error", "error": "Download failed. Check the URL and try again."})
            return
        # The file is ready; let the next download in this instance start
        # while this one is sent.
        _slots.release()
        holding = False
        path = done["path"]
        extension = os.path.splitext(path)[1].lstrip(".").lower()
        yield _line({"status": "done", "filename": _download_name(path, done.get("title"), extension),
                     "size": done["size"], "mime": MIME_TYPES.get(extension, "application/octet-stream"),
                     "title": done.get("title")})
        sent = 0
        with open(path, "rb") as source:
            while True:
                chunk = source.read(CHUNK)
                if not chunk:
                    break
                sent += len(chunk)
                yield chunk
        if sent == done["size"] and on_complete:
            on_complete()
    finally:
        if holding:
            _slots.release()
        if work:
            shutil.rmtree(work, ignore_errors=True)
