"""Analyze supported public URLs and expose only real extractor formats."""

import html
import copy
import json
import logging
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit

import binaries
import tokens
from config import youtube_proxy_args
from limits import DOWNLOAD_BYTES

from .detect import detect_url


class AnalysisError(Exception):
    def __init__(self, message, code="source_unavailable"):
        super().__init__(message)
        self.code = code


# Per-instance metadata cache; analyses themselves travel as signed tokens.
_metadata_cache = {}
_lock = threading.Lock()
CACHE_TTL = 600
ANALYSIS_PURPOSE = "analysis"
MAX_BYTES = DOWNLOAD_BYTES
# YouTube extraction solves a JavaScript challenge; on a basic container it can exceed 35 seconds.
YTDLP_ANALYZE_TIMEOUT = 75


def friendly_error(raw):
    low = (raw or "").lower()
    for needle, code, message in (
        ("private", "private", "This post is private. Only public media can be downloaded."),
        ("login required", "private", "This post requires sign-in and is unavailable here."),
        ("sign in", "restricted", "This source requires sign-in and is unavailable here."),
        ("age-restricted", "restricted", "Age-restricted media is unavailable here."),
        ("not available in your country", "region_restricted", "This media is unavailable in the server's region."),
        ("geo restrict", "region_restricted", "This media is unavailable in the server's region."),
        ("geo-restrict", "region_restricted", "This media is unavailable in the server's region."),
        ("not available from your location", "region_restricted", "This media is unavailable in the server's region."),
        ("not made this video available in your country", "region_restricted", "This media is unavailable in the server's region."),
        ("unexpected response from webpage request", "source_unavailable",
         "The source is blocking automated requests right now. Please try again later."),
        ("not found", "deleted", "This post was removed or could not be found."),
        ("404", "deleted", "This post was removed or could not be found."),
        ("live", "live", "Live streams cannot be processed while they are running."),
        ("unsupported url", "unsupported", "This URL is not supported by the source extractor."),
    ):
        if needle in low:
            return AnalysisError(message, code)
    return AnalysisError("Couldn't process this media. It may be unavailable, restricted, or unsupported.")


def _log_extractor_error(tool, stderr):
    """Keep the extractor's own reason in the server log, without media URLs."""
    lines = [line for line in (stderr or "").splitlines() if "ERROR" in line] or (stderr or "").splitlines()[-1:]
    if lines:
        logging.warning("%s failed: %s", tool, re.sub(r"https?://\S+", "<url>", lines[-1])[:300])


def _run(command, timeout=35):
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                              check=False, encoding="utf-8", errors="replace",
                              env=binaries.subprocess_env())
    except subprocess.TimeoutExpired as exc:
        raise AnalysisError("The source took too long to respond. Please try again.", "timeout") from exc
    except OSError as exc:
        raise AnalysisError("The media extractor is unavailable on this server.", "server_error") from exc
    if proc.returncode:
        _log_extractor_error(next((part for part in command if part in ("yt_dlp", "gallery_dl")), command[0]), proc.stderr)
        raise friendly_error(proc.stderr)
    if len(proc.stdout) > 4_000_000:
        raise AnalysisError("This post contains too many items to process.", "too_large")
    return proc.stdout


def _safe_text(value, limit=180):
    return re.sub(r"[\x00-\x1f\x7f]", "", str(value or "")).strip()[:limit]


def _estimate(item):
    size = item.get("filesize") or item.get("filesize_approx")
    return int(size) if isinstance(size, (int, float)) and size > 0 else None


def _bitrate_size(item, duration):
    bitrate = item.get("tbr") or item.get("vbr") or item.get("abr")
    if (not isinstance(bitrate, (int, float)) or bitrate <= 0 or
            not isinstance(duration, (int, float)) or duration <= 0):
        return None
    return int(bitrate * 125 * duration)


def _combined_size(video, audio, duration):
    """Never present a known audio size as the size of an unknown video."""
    video_size = _estimate(video)
    audio_size = _estimate(audio) if audio else 0
    video_rough = _bitrate_size(video, duration)
    audio_rough = _bitrate_size(audio, duration) if audio else 0
    rough = ((video_rough or 0) + (audio_rough or 0)
             if video_rough and (not audio or audio_rough) else None)
    complete = video_size is not None and audio_size is not None
    if complete:
        size = video_size + audio_size
        estimated = not video.get("filesize") or bool(audio and not audio.get("filesize"))
    elif video_size is not None and audio_rough:
        size, estimated = video_size + audio_rough, True
    elif video_rough and audio_size is not None:
        size, estimated = video_rough + audio_size, True
    else:
        size, estimated = rough, rough is not None
    return size, estimated, rough


def _unknown_height_label(f):
    format_id = str(f.get("format_id") or "").lower()
    return format_id.upper() if format_id in ("hd", "sd") else "Source video"


def _yt_formats(info, allow_silent=False):
    """Real video/audio choices from yt-dlp metadata.

    Some extractors (Facebook, Instagram) list progressive MP4 files without a
    height or codecs. A file with both codecs unknown is a muxed video, as in
    yt-dlp's own format selection. Video without audio is offered only when
    allow_silent is set and the source exposes no audio stream at all; YouTube
    never sets it, so a missing audio stream is not hidden behind a silent file.
    """
    formats = info.get("formats") or []
    audio = [f for f in formats if f.get("acodec") not in (None, "none") and
             f.get("vcodec") in (None, "none") and f.get("format_id")]
    audio.sort(key=lambda f: (f.get("abr") or 0, _estimate(f) or 0), reverse=True)
    source_has_audio = any(f.get("acodec") not in (None, "none") for f in formats)
    result = []
    seen = set()
    # yt-dlp lists formats worst to best, so the original position breaks ties.
    ordered = sorted(enumerate(formats), key=lambda pair: (pair[1].get("height") or 0, pair[1].get("tbr") or 0, pair[0]), reverse=True)
    for _, f in ordered:
        vcodec, acodec = f.get("vcodec"), f.get("acodec")
        if vcodec == "none" or f.get("ext") not in ("mp4", "webm") or not f.get("format_id"):
            continue
        height = f.get("height")
        if vcodec is None and not height and acodec not in (None, "none"):
            continue  # an audio stream with no video details
        if height and height > 2160:
            continue
        label = f"{height}p" if height else _unknown_height_label(f)
        key = (f["ext"], label)
        if key in seen:
            continue
        has_audio = acodec not in (None, "none") or (acodec is None and vcodec is None)
        partner = None if has_audio else next((a for a in audio if a.get("ext") == ("m4a" if f["ext"] == "mp4" else "webm")), None)
        silent = not has_audio and not partner
        if silent and (source_has_audio or not allow_silent):
            continue
        size, estimated, rough = _combined_size(f, partner, info.get("duration"))
        if (size and size > MAX_BYTES) or (estimated and rough and rough > MAX_BYTES * 1.25):
            continue
        seen.add(key)
        selector = f["format_id"] + ("+" + partner["format_id"] if partner else "")
        result.append({"id": f"v{len(result)}", "type": "video", "extension": f["ext"],
                       "quality": label + (" · no audio" if silent else ""),
                       "resolution": [f.get("width"), height] if height else None,
                       "bitrate": int(f["tbr"]) if f.get("tbr") else None,
                       "filesize": size, "filesize_estimated": estimated,
                       "_spec": {"engine": "yt-dlp", "selector": selector, "extension": f["ext"]}})
        if len(result) >= 12:
            break
    if audio or any(f.get("acodec") not in (None, "none") for f in formats):
        best = audio[0] if audio else next(f for f in formats if f.get("acodec") not in (None, "none"))
        audio_selector = str(best["format_id"])
        if best.get("ext") in ("m4a", "mp3", "webm") and _estimate(best) != 0:
            ext = best["ext"]
            result.append({"id": "a-source", "type": "audio", "extension": ext,
                           "quality": "Original audio", "resolution": None,
                           "bitrate": int(best["abr"]) if best.get("abr") else None,
                           "filesize": _estimate(best),
                           "filesize_estimated": not bool(best.get("filesize")),
                           "_spec": {"engine": "yt-dlp", "selector": audio_selector, "extension": ext}})
        result.append({"id": "a-mp3", "type": "audio", "extension": "mp3",
                       "quality": "Converted MP3", "resolution": None, "bitrate": None,
                       "filesize": None,
                       "_spec": {"engine": "yt-dlp", "selector": audio_selector,
                                 "extension": "mp3", "convert_mp3": True}})
    return result


def _yt_analyze(detection):
    output = _run([*binaries.ytdlp(), "--ignore-config", "--no-playlist", "--skip-download",
                   "--dump-single-json", "--no-warnings", "--no-overwrites",
                   "--use-extractors", "default,-generic", *binaries.ytdlp_tool_args(),
                   *youtube_proxy_args(detection.normalized_url),
                   "--", detection.normalized_url], timeout=YTDLP_ANALYZE_TIMEOUT)
    try:
        info = json.loads(output)
    except (ValueError, TypeError) as exc:
        raise AnalysisError("The source returned unreadable media details.") from exc
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise AnalysisError("Live streams cannot be processed while they are running.", "live")
    if info.get("_type") in ("playlist", "multi_video"):
        raise AnalysisError("Use a link to one video or post instead of a playlist.", "unsupported")
    result = _yt_formats(info, allow_silent=detection.platform != "youtube")
    if not result:
        raise AnalysisError("No downloadable public formats were returned for this media.", "no_formats")
    return {"platform": detection.platform, "type": detection.content_type,
            "title": _safe_text(info.get("title") or "Untitled media"),
            "author": _safe_text(info.get("uploader") or info.get("channel") or info.get("creator")),
            "thumbnail": info.get("thumbnail") if str(info.get("thumbnail", "")).startswith("https://") else None,
            "duration": info.get("duration"), "formats": result}


def _gallery_analyze(detection):
    output = _run([*binaries.gallery_dl(), "--config-ignore", "--no-input", "--dump-json",
                   "--range", "1-12", "--", detection.normalized_url], timeout=35)
    try:
        messages = json.loads(output)
    except (ValueError, TypeError) as exc:
        raise AnalysisError("The source returned unreadable media details.") from exc
    if not isinstance(messages, list):
        raise AnalysisError("No public media was returned for this post.", "no_formats")
    media = [m for m in messages if isinstance(m, list) and len(m) >= 3 and m[0] == 3 and isinstance(m[2], dict)]
    result = []
    for index, item in enumerate(media[:12], start=1):
        meta = item[2]
        ext = str(meta.get("extension") or "").lower().lstrip(".")
        if ext not in ("jpg", "jpeg", "png", "webp", "gif", "mp4", "webm"):
            continue
        kind = "video" if ext in ("mp4", "webm") else "image"
        result.append({"id": f"g{index}", "type": kind, "extension": ext,
                       "quality": f"Item {index} · original", "resolution": None,
                       "bitrate": None, "filesize": None,
                       "_spec": {"engine": "gallery-dl", "index": index, "extension": ext}})
    if not result:
        raise AnalysisError("No accessible public images or videos were found in this post.", "no_formats")
    first = media[0][2]
    return {"platform": detection.platform, "type": detection.content_type,
            "title": _safe_text(first.get("description") or first.get("title") or f"{detection.platform.title()} media"),
            "author": _safe_text(first.get("username") or first.get("user") or first.get("owner")),
            "thumbnail": None, "duration": None, "formats": result}


def _threads_analyze(detection):
    # Threads has no stable yt-dlp extractor. Public pages sometimes expose an
    # Open Graph video; use it only when served by Meta's media CDN.
    import requests
    try:
        with requests.get(detection.normalized_url, timeout=(5, 12), allow_redirects=False, stream=True,
                          headers={"User-Agent": "Mozilla/5.0 (compatible; SaveFromNet/1.0)"}) as response:
            length = response.headers.get("Content-Length", "0")
            if response.status_code != 200 or (length.isdigit() and int(length) > 2_000_000):
                raise AnalysisError("This Threads post is unavailable or requires sign-in.", "source_unavailable")
            chunks = []
            total = 0
            for chunk in response.iter_content(64 * 1024):
                total += len(chunk)
                if total > 2_000_000:
                    raise AnalysisError("This Threads page is too large to inspect.", "too_large")
                chunks.append(chunk)
            page_html = b"".join(chunks).decode("utf-8", "replace")
    except requests.RequestException as exc:
        raise AnalysisError("This Threads post is unavailable right now.", "source_unavailable") from exc
    tags = {}
    for tag in re.findall(r"<meta\b[^>]*>", page_html, re.I):
        attrs = dict((k.lower(), html.unescape(v)) for k, v in re.findall(r'(property|name|content)=["\']([^"\']+)["\']', tag, re.I))
        if attrs.get("property") and attrs.get("content"):
            tags[attrs["property"]] = attrs["content"]
    media_url = tags.get("og:video:secure_url") or tags.get("og:video")
    host = (urlsplit(media_url).hostname or "").lower() if media_url else ""
    if not (media_url and media_url.startswith("https://") and
            (host.endswith(".cdninstagram.com") or host.endswith(".fbcdn.net"))):
        raise AnalysisError("No public video was exposed for this Threads post.", "no_formats")
    return {"platform": "threads", "type": "post", "title": _safe_text(tags.get("og:title") or "Threads video"),
            "author": "", "thumbnail": tags.get("og:image"), "duration": None,
            "formats": [{"id": "t-video", "type": "video", "extension": "mp4", "quality": "Source video",
                         "resolution": None, "bitrate": None, "filesize": None,
                         "_spec": {"engine": "threads", "media_url": media_url, "extension": "mp4"}}]}


def analyze(raw_url, owner_id):
    detection = detect_url(raw_url)
    with _lock:
        cached = _metadata_cache.get(detection.normalized_url)
        result = copy.deepcopy(cached["result"]) if cached and cached["expires"] > time.time() else None
    if result is None:
        if detection.extractor == "gallery-dl":
            try:
                result = _gallery_analyze(detection)
            except AnalysisError as gallery_error:
                if detection.platform == "pinterest":
                    result = _yt_analyze(detection)
                elif detection.platform == "instagram" and detection.content_type == "post":
                    # gallery-dl is often sent to Instagram's login page; yt-dlp
                    # can still read a public video post. Photo posts keep the original error.
                    try:
                        result = _yt_analyze(detection)
                    except AnalysisError:
                        raise gallery_error from None
                else:
                    raise
        elif detection.extractor == "threads":
            result = _threads_analyze(detection)
        else:
            result = _yt_analyze(detection)
        with _lock:
            _metadata_cache[detection.normalized_url] = {"result": copy.deepcopy(result), "expires": time.time() + 90}
    result["type"] = detection.content_type
    specs = {}
    for item in result["formats"]:
        spec = item.pop("_spec")
        spec["label"] = f"{item['extension'].upper()} {item['quality']}"
        specs[item["id"]] = spec
    with _lock:
        now = time.time()
        for key in list(_metadata_cache):
            if _metadata_cache[key]["expires"] < now:
                del _metadata_cache[key]
    result["analysis_id"] = tokens.sign(ANALYSIS_PURPOSE, {
        "o": owner_id, "u": detection.normalized_url, "p": detection.platform,
        "t": result.get("title") or "", "s": specs}, CACHE_TTL)
    result["detected"] = detection.as_dict()
    return result


def resolve(analysis_id, format_id, owner_id):
    """Return (url, platform, spec, title) from a signed analysis token."""
    item = tokens.verify(ANALYSIS_PURPOSE, analysis_id)
    if not item or item.get("o") != owner_id:
        raise AnalysisError("Analysis expired. Paste the URL again to refresh formats.", "expired")
    spec = (item.get("s") or {}).get(format_id) if isinstance(format_id, str) else None
    if not isinstance(spec, dict):
        raise AnalysisError("That format was not returned by the source.", "invalid_format")
    return item["u"], item["p"], spec, item.get("t") or ""
