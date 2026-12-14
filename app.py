"""SaveFromNet public site and JSON API."""

import hmac
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from xml.sax.saxutils import escape as xml_escape

from flask import Flask, g, jsonify, render_template, request, send_file, Response

import batch_pass
import config
import binaries
import db
import developer_api
import downloader
import edge
import limits
import platform_routes
import store
import tokens
from extractors import AnalysisError, DetectError, analyze, detect_url
from extractors.service import resolve
from guides import BY_SLUG as GUIDES_BY_SLUG, GUIDES
from growth_tools import BY_SLUG as GROWTH_BY_SLUG, GROWTH_TOOLS, LISTED_GROWTH_TOOLS, NOINDEX_SLUGS
from image_tools import BY_SLUG as IMAGE_BY_SLUG, IMAGE_TOOLS
from localized_pages import LANGUAGE_UI, LOCALIZED_GUIDES, LOCALIZED_TOOLS, PUBLISHED_SLUGS, alternates
from public_pages import BY_SLUG as PAGES_BY_SLUG, PAGES, TOOL_GROUPS
from tools import BY_SLUG, PLATFORMS, TOOLS, related_tools
from transcripts import get_transcript
from utility_pages import BY_SLUG as UTILITY_BY_SLUG, UTILITY_TOOLS

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = limits.MAX_BODY_BYTES
app.register_blueprint(platform_routes.bp)
app.register_blueprint(batch_pass.bp)
app.register_blueprint(developer_api.bp)
db.init_db()
CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{43}$")
SITE_URL = "https://savefromnet.fun"
_limits = defaultdict(deque)
_limits_lock = threading.Lock()
# Per-instance concurrency; Vercel adds instances when these are busy.
_analysis_slots = threading.BoundedSemaphore(4)
_image_slots = threading.BoundedSemaphore(2)
_media_slots = threading.BoundedSemaphore(1)
# Largest body each API path accepts (multipart overhead included).
_UPLOAD_SLACK = 512 * 1024
BODY_LIMITS = {
    "/api/image/batch": limits.BATCH_UPLOAD_BYTES + _UPLOAD_SLACK,
    "/api/media/process": limits.MEDIA_UPLOAD_BYTES + _UPLOAD_SLACK,
    "/api/image/process": limits.IMAGE_UPLOAD_BYTES + _UPLOAD_SLACK,
    "/api/batch-pass/webhook": 65536,
    "/api/developer/webhook": 65536,
}
# Per-IP limits shared by all instances (formerly Cloudflare rate-limit bindings).
UPLOAD_TOOLS = {"/api/image/process": "image", "/api/image/batch": "image-batch",
                "/api/media/process": "media", "/api/thumbnail": "thumbnail"}
IP_LIMITS = {"/api/download": ("download", 2), "/api/analyze": ("analyze", 8),
             "/api/transcript": ("analyze", 8), "/api/v1/youtube/transcript": ("analyze", 8),
             "/api/event": ("event", 30)}


@app.errorhandler(413)
def request_too_large(_error):
    if request.path.startswith("/api/"):
        return _json_error(f"The request is too large. Use an image under {limits.IMAGE_UPLOAD_MB} MB, a batch under "
                           f"{limits.BATCH_UPLOAD_MB} MB, or paste one media URL.", "request_too_large", 413)
    return "Request too large", 413


@app.errorhandler(500)
def internal_error(_error):
    if request.path.startswith("/api/"):
        return _json_error("A server error occurred. Please try again.", "server_error", 500)
    return "Server error", 500


def _json_error(message, code="error", status=400):
    return jsonify({"error": message, "code": code}), status


def _rate_limit(owner, action, max_calls, period=60):
    key = (owner, action)
    with _limits_lock:
        calls = _limits[key]
        now = time.monotonic()
        while calls and now - calls[0] > period:
            calls.popleft()
        if len(calls) >= max_calls:
            db.record_event("rate_limited", "unknown", "universal-video-downloader")
            return False
        calls.append(now)
        return True


def _too_many(message, tool="unknown"):
    db.record_event("rate_limited", "unknown", tool)
    response = jsonify({"error": message, "code": "rate_limited"})
    response.status_code = 429
    response.headers["Retry-After"] = "60"
    return response


def _edge_guard():
    """Origin checks and per-IP limits that the Cloudflare Worker applied."""
    if request.method != "POST":
        return None
    path, ip = request.path, edge.client_ip()
    # Local development and the test client reach the app from loopback; on
    # Vercel the client address always comes from x-vercel-forwarded-for.
    limited = config.ON_VERCEL or ip not in ("127.0.0.1", "::1")
    if path in UPLOAD_TOOLS:
        if not edge.same_origin():
            return Response("Forbidden", 403)
        tool = UPLOAD_TOOLS[path]
        if limited and not store.rate_limit("download", f"{tool}:{ip}", 2):
            return _too_many("Too many processing requests. Please try again in a minute.",
                             "batch-image-converter" if tool == "image-batch" else tool)
    elif path in ("/api/translate", "/api/weather/us"):
        if not edge.same_origin():
            return Response("Forbidden", 403)
        if limited and not store.rate_limit("analyze", f"{path}:{ip}", 8):
            return _too_many("Too many requests. Please try again shortly.")
    elif path in IP_LIMITS:
        name, limit = IP_LIMITS[path]
        if limited and not store.rate_limit(name, ip, limit):
            return _too_many("Too many requests. Please try again shortly.")
    return None


@app.before_request
def identify_client():
    if request.path == "/healthz":
        return None
    if request.path.startswith("/api/"):
        if (request.content_length or 0) > BODY_LIMITS.get(request.path, 4096):
            return _json_error("The request is too large.", "request_too_large", 413)
        blocked = _edge_guard()
        if blocked is not None:
            return blocked
    client_id = request.cookies.get("client_id", "")
    if not CLIENT_ID.fullmatch(client_id):
        client_id = secrets.token_urlsafe(32)
        g.new_client_id = client_id
    g.client_id = client_id
    return None


@app.context_processor
def page_limits():
    return {"limits": limits.as_context()}


@app.after_request
def persist_client(response):
    client_id = getattr(g, "new_client_id", None)
    if client_id:
        response.set_cookie("client_id", client_id, max_age=30 * 24 * 3600,
                            secure=request.is_secure or request.headers.get("X-Forwarded-Proto") == "https",
                            httponly=True, samesite="Lax")
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    if request.path.startswith("/api/") or request.path in ("/healthz", "/sw.js"):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


def _filter_formats(tool, media):
    if tool.platform != "universal" and tool.platform != media["platform"]:
        raise AnalysisError(f"Use a {tool.platform.title()} URL with this tool.", "wrong_platform")
    if media["type"] not in tool.content_types:
        raise AnalysisError("This tool needs a different kind of link. Check the supported URLs below.", "wrong_content_type")
    slug = tool.slug
    formats = media["formats"]
    if slug.endswith("to-mp3") or slug in ("youtube-audio-downloader", "youtube-song-downloader", "youtube-music-downloader"):
        formats = [f for f in formats if f["type"] == "audio" and (not slug.endswith("to-mp3") or f["extension"] == "mp3")]
    elif slug == "youtube-to-mp4":
        formats = [f for f in formats if f["extension"] == "mp4" and f["type"] == "video"]
    elif slug == "instagram-photo-downloader":
        formats = [f for f in formats if f["type"] == "image"]
    elif slug in ("instagram-video-downloader", "instagram-reels-downloader", "youtube-video-downloader", "youtube-shorts-downloader", "youtube-movies-downloader", "facebook-video-downloader", "reddit-video-downloader", "threads-video-downloader", "dailymotion-video-downloader"):
        formats = [f for f in formats if f["type"] == "video"]
    if not formats:
        raise AnalysisError("This source has no accessible format for this tool. Try a related tool.", "no_formats")
    media["formats"] = formats
    return media


def _related_guides(guide):
    if not guide:
        return ()
    platform = BY_SLUG[guide.tool_slug].platform
    candidates = list(guide.related)
    candidates += [item.slug for item in reversed(GUIDES)
                   if item.slug != guide.slug and BY_SLUG[item.tool_slug].platform == platform]
    candidates.append("why-media-links-fail")
    return tuple(GUIDES_BY_SLUG[slug] for slug in dict.fromkeys(candidates)
                 if slug != guide.slug and slug in GUIDES_BY_SLUG)[:4]


def _page(tool=None, guide=None, guide_index=False):
    platform_home = next((item for item in TOOLS if tool and item.platform == tool.platform), None)
    primary_tools = [next(item for item in TOOLS if item.platform == platform) for platform in PLATFORMS]
    featured_tools = [BY_SLUG[slug] for slug in (
        "youtube-downloader", "youtube-video-downloader", "youtube-shorts-downloader",
        "youtube-to-mp3", "youtube-to-transcript", "youtube-to-mp4", "instagram-downloader",
        "tiktok-downloader", "facebook-video-downloader",
        "reddit-video-downloader", "universal-video-downloader",
    )]
    quick_links = []
    if tool and tool.platform != "universal":
        quick_links = [tool] + [item for item in TOOLS if item.platform == tool.platform and item.slug != tool.slug]
        quick_links += [BY_SLUG["universal-video-downloader"]] + primary_tools
    else:
        quick_links = primary_tools
    quick_links = list({item.slug: item for item in quick_links}.values())[:8]
    if guide:
        title = f"{guide.title} | SaveFromNet Guides"
        description = guide.description
        canonical = SITE_URL + guide.path
    elif guide_index:
        title = "Media Download Guides | SaveFromNet"
        description = "Practical guides to public video, photo and audio links, available formats and common download problems across eight supported platforms."
        canonical = SITE_URL + "/guides"
    else:
        title = tool.seo_title if tool else "SaveFromNet | Video Downloader & Converter"
        description = tool.seo_description if tool else "Use SaveFromNet to download public videos, Shorts, Reels, photos and audio you may save. Paste a supported link and see real formats before processing."
        canonical = SITE_URL + tool.path if tool else SITE_URL + "/"
    if guide:
        schema = [{"@context": "https://schema.org", "@type": "Article", "headline": guide.title,
                   "description": description, "mainEntityOfPage": canonical,
                   "publisher": {"@type": "Organization", "name": "SaveFromNet", "url": SITE_URL}}]
    elif guide_index:
        schema = [{"@context": "https://schema.org", "@type": "CollectionPage", "name": "Media Download Guides",
                   "description": description, "url": canonical}]
    else:
        schema = [{"@context": "https://schema.org", "@type": "WebApplication", "name": tool.name if tool else "SaveFromNet",
                   "applicationCategory": "MultimediaApplication", "operatingSystem": "Any",
                   "url": canonical, "description": description,
                   "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"}}]
    if not tool and not guide and not guide_index:
        schema.append({"@context": "https://schema.org", "@type": "WebSite",
                       "name": "SaveFromNet", "alternateName": "SaveFromNet.fun", "url": SITE_URL + "/"})
    if guide:
        schema.append({"@context": "https://schema.org", "@type": "FAQPage",
                       "mainEntity": [{"@type": "Question", "name": q,
                                       "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in guide.faq]})
    elif tool:
        schema.append({"@context": "https://schema.org", "@type": "FAQPage",
                       "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}
                                      for q, a in tool.faq]})
    if guide or guide_index:
        schema.append({"@context": "https://schema.org", "@type": "BreadcrumbList",
                       "itemListElement": [{"@type": "ListItem", "position": 1, "name": "Home", "item": SITE_URL + "/"},
                                           {"@type": "ListItem", "position": 2, "name": "Guides", "item": SITE_URL + "/guides"}]
                                          + ([{"@type": "ListItem", "position": 3, "name": guide.title, "item": canonical}] if guide else [])})
    elif tool:
        schema.append({"@context": "https://schema.org", "@type": "BreadcrumbList",
                       "itemListElement": [{"@type": "ListItem", "position": 1, "name": "Home", "item": SITE_URL + "/"}]
                                          + ([{"@type": "ListItem", "position": 2, "name": platform_home.name,
                                               "item": SITE_URL + platform_home.path}] if platform_home and platform_home.slug != tool.slug else [])
                                          + [{"@type": "ListItem", "position": 3 if platform_home and platform_home.slug != tool.slug else 2,
                                              "name": tool.name, "item": canonical}]})
    platform_guides = {"youtube": "youtube-video-formats", "instagram": "instagram-public-media",
                       "tiktok": "tiktok-video-and-audio", "facebook": "facebook-public-videos",
                       "pinterest": "pinterest-pin-media", "reddit": "reddit-video-with-audio",
                       "threads": "threads-video-availability", "dailymotion": "dailymotion-video-quality"}
    platform_guide = GUIDES_BY_SLUG.get(platform_guides.get(tool.platform)) if tool else None
    translations = [(lang, f"/{lang}/{tool.slug}", LANGUAGE_UI[lang]["name"], LOCALIZED_TOOLS[lang][tool.slug].heading)
                    for lang in LANGUAGE_UI] if tool and not guide and tool.slug in PUBLISHED_SLUGS else []
    return render_template("site.html", tool=tool, title=title, description=description,
                           translations=translations,
                           canonical=canonical, tools=TOOLS, platforms=PLATFORMS,
                           alternate_urls=alternates(SITE_URL, tool.slug if tool else None) if not (guide or guide_index) else (),
                           related=related_tools(tool) if tool else featured_tools, schema=schema,
                           guide=guide, guide_index=guide_index, guides=GUIDES,
                           related_guides=_related_guides(guide),
                           platform_guide=platform_guide, platform_home=platform_home,
                           quick_links=quick_links, utility_tools=UTILITY_TOOLS,
                           growth_tools=GROWTH_TOOLS, listed_growth_tools=LISTED_GROWTH_TOOLS)


@app.get("/")
def index():
    return _page()


def _localized_page(lang, slug=None):
    ui = LANGUAGE_UI[lang]
    copy = LOCALIZED_TOOLS[lang].get(slug) if slug else None
    if slug and not copy:
        return render_template("404.html", tools=TOOLS), 404
    guide = LOCALIZED_GUIDES[lang].get(slug) if slug else None
    tool = BY_SLUG[slug] if slug else None
    path = f"/{lang}" + (f"/{slug}" if slug else "")
    canonical = SITE_URL + path
    heading = copy.heading if copy else ui["home_heading"]
    intro = copy.intro if copy else ui["home_intro"]
    title = f"{heading} | SaveFromNet" if copy else ui["home_title"]
    description = f"{intro} {copy.formats}" if copy else intro
    faq = [(copy.question, copy.answer)] if copy else [(ui["faq_home_question"], ui["faq_home_answer"])]
    faq += guide.faq if guide else ()
    faq.append((ui["faq_availability_question"], ui["faq_availability_answer"]))
    schema = [
        {"@context": "https://schema.org", "@type": "WebApplication", "name": heading,
         "description": description, "url": canonical, "applicationCategory": "MultimediaApplication",
         "operatingSystem": "Any", "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"}},
        {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": ui["home_heading"], "item": SITE_URL + f"/{lang}"}
        ] + ([{"@type": "ListItem", "position": 2, "name": heading, "item": canonical}] if tool else [])},
        {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
            {"@type": "Question", "name": question, "acceptedAnswer": {"@type": "Answer", "text": answer}}
            for question, answer in faq]},
    ]
    related = [item for item in related_tools(tool) if item.slug in PUBLISHED_SLUGS] if tool else []
    if not related:
        related = [BY_SLUG[item] for item in PUBLISHED_SLUGS[:8]]
    return render_template("localized_page.html", lang=lang, ui=ui, copy=copy, guide=guide, tool=tool,
                           heading=heading, intro=intro, title=title, description=description,
                           canonical=canonical, schema=schema, faq=faq,
                           alternate_urls=alternates(SITE_URL, slug),
                           localized_tools=LOCALIZED_TOOLS[lang], related=related,
                           all_slugs=PUBLISHED_SLUGS)


@app.get("/es")
@app.get("/fr")
def localized_home():
    return _localized_page(request.path[1:])


@app.get("/es/<slug>")
@app.get("/fr/<slug>")
def localized_tool(slug):
    return _localized_page(request.path.split("/")[1], slug)


@app.get("/guides")
def guides_index():
    return _page(guide_index=True)


@app.get("/guides/<slug>")
def guide_page(slug):
    guide = GUIDES_BY_SLUG.get(slug)
    if not guide:
        return render_template("404.html", tools=TOOLS), 404
    return _page(tool=BY_SLUG[guide.tool_slug], guide=guide)


@app.get("/sw.js")
def service_worker():
    response = send_file(os.path.join(app.root_path, "sw.js"), mimetype="application/javascript")
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/batch-image-converter")
def batch_image_converter():
    canonical = SITE_URL + "/batch-image-converter"
    title = "Batch Image Converter & Resizer | SaveFromNet"
    description = "Convert or resize up to five JPG, PNG, WebP or HEIC images at once. Choose a real output format and download your processed images together in a ZIP."
    schema = [
        {"@context": "https://schema.org", "@type": "WebApplication",
         "name": "Batch Image Converter & Resizer", "description": description,
         "applicationCategory": "MultimediaApplication", "operatingSystem": "Any",
         "url": canonical, "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"}},
        {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": SITE_URL + "/"},
            {"@type": "ListItem", "position": 2, "name": "Tools", "item": SITE_URL + "/tools"},
            {"@type": "ListItem", "position": 3, "name": "Batch Image Converter & Resizer", "item": canonical}]},
    ]
    return render_template("site.html", batch_tool=True, title=title,
                           description=description, canonical=canonical, schema=schema,
                           tool=None, guide=None, guide_index=False, tools=TOOLS,
                           platforms=PLATFORMS, guides=GUIDES)


def _content_page(page):
    canonical = SITE_URL + page.path
    schema = [
        {"@context": "https://schema.org", "@type": page.schema_type,
         "name": page.heading, "description": page.description, "url": canonical},
        {"@context": "https://schema.org", "@type": "BreadcrumbList",
         "itemListElement": [
             {"@type": "ListItem", "position": 1, "name": "Home", "item": SITE_URL + "/"},
             {"@type": "ListItem", "position": 2, "name": page.heading, "item": canonical},
         ]},
    ]
    growth_tool = GROWTH_BY_SLUG.get(page.slug)
    if growth_tool:
        schema[0]["operatingSystem"] = "Any"
        schema[0]["offers"] = {"@type": "Offer", "price": "0", "priceCurrency": "USD"}
        schema.append({"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
            {"@type": "Question", "name": question,
             "acceptedAnswer": {"@type": "Answer", "text": answer}}
            for question, answer in growth_tool.faq]})
    groups = [(name, [BY_SLUG[slug] for slug in slugs]) for name, slugs in TOOL_GROUPS]
    return render_template("site.html", content_page=page, tool_groups=groups,
                           image_tools=IMAGE_TOOLS,
                           utility_tool=UTILITY_BY_SLUG.get(page.slug), utility_tools=UTILITY_TOOLS,
                           growth_tool=growth_tool, growth_tools=GROWTH_TOOLS,
                           listed_growth_tools=LISTED_GROWTH_TOOLS,
                           robots="noindex,follow" if page.slug in NOINDEX_SLUGS else None,
                           title=page.title, description=page.description,
                           canonical=canonical, schema=schema, tool=None,
                           guide=None, guide_index=False, tools=TOOLS,
                           platforms=PLATFORMS, guides=GUIDES,
                           featured_guides=GUIDES[-6:])


@app.get("/<slug>")
def tool_page(slug):
    image_tool = IMAGE_BY_SLUG.get(slug)
    if image_tool:
        canonical = SITE_URL + image_tool.path
        schema = [
            {"@context": "https://schema.org", "@type": "WebApplication", "name": image_tool.name,
             "description": image_tool.description, "applicationCategory": "MultimediaApplication",
             "operatingSystem": "Any", "url": canonical,
             "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"}},
            {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
                {"@type": "Question", "name": question, "acceptedAnswer": {"@type": "Answer", "text": answer}}
                for question, answer in image_tool.faq]},
            {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "Home", "item": SITE_URL + "/"},
                {"@type": "ListItem", "position": 2, "name": "Tools", "item": SITE_URL + "/tools"},
                {"@type": "ListItem", "position": 3, "name": image_tool.name, "item": canonical}]},
        ]
        return render_template("site.html", image_tool=image_tool, image_tools=IMAGE_TOOLS,
                               title=image_tool.title, description=image_tool.description,
                               canonical=canonical, schema=schema, tool=None, guide=None,
                               guide_index=False, tools=TOOLS, platforms=PLATFORMS, guides=GUIDES)
    tool = BY_SLUG.get(slug)
    if tool:
        return _page(tool)
    page = PAGES_BY_SLUG.get(slug)
    if page:
        return _content_page(page)
    return render_template("404.html", tools=TOOLS), 404


@app.post("/api/translate")
def api_translate():
    from growth_services import GrowthServiceError, translate_text

    if not _rate_limit(g.client_id, "translate", 4):
        return _json_error("Too many translations. Please try again shortly.", "rate_limited", 429)
    if request.content_length is not None and request.content_length > 4096:
        return _json_error("Use a shorter request.", "request_too_large", 413)
    if len(request.get_data(cache=True)) > 4096:
        return _json_error("Use a shorter request.", "request_too_large", 413)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _json_error("Enter text and choose both languages.", "invalid_input", 400)
    try:
        result = translate_text(body.get("text"), body.get("source"), body.get("target"))
    except GrowthServiceError as exc:
        return _json_error(str(exc), exc.code, exc.status)
    return jsonify(result)


@app.post("/api/weather/us")
def api_us_weather():
    from growth_services import GrowthServiceError, us_forecast

    if not _rate_limit(g.client_id, "weather", 4):
        return _json_error("Too many forecast requests. Please try again shortly.", "rate_limited", 429)
    if request.content_length is not None and request.content_length > 4096:
        return _json_error("Use a shorter request.", "request_too_large", 413)
    if len(request.get_data(cache=True)) > 4096:
        return _json_error("Use a shorter request.", "request_too_large", 413)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _json_error("Enter a five-digit US ZIP code.", "invalid_zip", 400)
    try:
        result = us_forecast(body.get("zip"))
    except GrowthServiceError as exc:
        return _json_error(str(exc), exc.code, exc.status)
    return jsonify(result)


@app.post("/api/image/process")
def api_image_process():
    if not _rate_limit(g.client_id, "image_process", 2):
        return _json_error("Too many image requests. Please try again in a minute.", "rate_limited", 429)
    tool = IMAGE_BY_SLUG.get(request.form.get("tool", ""))
    if not tool:
        return _json_error("Choose a valid image tool.", "invalid_tool")
    upload = request.files.get("image")
    if not upload:
        return _json_error("Choose an image to upload.", "invalid_image")
    from image_processing import ImageProcessError, process_image
    if not _image_slots.acquire(blocking=False):
        return _json_error("Image processing is busy. Please try again shortly.", "busy", 429)
    try:
        output, filename, mime, details = process_image(upload, tool, request.form.get("quality"), request.form.get("width"), request.form)
    except ImageProcessError as exc:
        db.record_event("processing_failed", "unknown", "image")
        return _json_error(str(exc), "invalid_image", 422)
    finally:
        _image_slots.release()
    db.record_event("image_processed", "unknown", "image")
    response = send_file(output, mimetype=mime, as_attachment=True, download_name=filename)
    response.headers["X-SFN-Input-Bytes"] = str(details["input_bytes"])
    response.headers["X-SFN-Output-Bytes"] = str(details["output_bytes"])
    response.headers["X-SFN-Dimensions"] = f'{details["width"]}x{details["height"]}'
    return response


@app.post("/api/media/process")
def api_media_process():
    if not _rate_limit(g.client_id, "media_process", 2):
        return _json_error("Too many media requests. Please try again in a minute.", "rate_limited", 429)
    slug = request.form.get("tool", "")
    if slug not in UTILITY_BY_SLUG or slug == "youtube-thumbnail-downloader":
        return _json_error("Choose a valid media tool.", "invalid_tool")
    upload = request.files.get("media")
    if not upload:
        return _json_error("Choose a media file to upload.", "invalid_media")
    from media_processing import MediaProcessError, process_media

    if not _media_slots.acquire(blocking=False):
        return _json_error("Media processing is busy. Please try again shortly.", "busy", 429)
    try:
        output, filename, mime, details = process_media(upload, slug, request.form.get("start"), request.form.get("end"))
    except MediaProcessError as exc:
        db.record_event("processing_failed", "unknown", "media-upload")
        return _json_error(str(exc), "invalid_media", 422)
    finally:
        _media_slots.release()
    db.record_event("media_processed", "unknown", "media-upload")
    response = send_file(output, mimetype=mime, as_attachment=True, download_name=filename)
    response.headers["X-SFN-Input-Bytes"] = str(details["input_bytes"])
    response.headers["X-SFN-Output-Bytes"] = str(details["output_bytes"])
    return response


@app.post("/api/thumbnail")
def api_thumbnail():
    if not _rate_limit(g.client_id, "thumbnail", 4):
        return _json_error("Too many thumbnail requests. Please try again in a minute.", "rate_limited", 429)
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or not isinstance(body.get("url"), str):
        return _json_error("Paste one YouTube video URL.", "invalid_url")
    from youtube_thumbnails import ThumbnailError, get_thumbnail

    try:
        output, filename = get_thumbnail(body["url"])
    except ThumbnailError as exc:
        db.record_event("processing_failed", "youtube", "youtube-thumbnail-downloader")
        return _json_error(str(exc), "thumbnail_unavailable", 422)
    db.record_event("thumbnail_processed", "youtube", "youtube-thumbnail-downloader")
    return send_file(output, mimetype="image/jpeg", as_attachment=True, download_name=filename)


@app.post("/api/image/batch")
def api_image_batch():
    if not _rate_limit(g.client_id, "image_batch", 2):
        return _json_error("Too many batches. Please try again in a minute.", "rate_limited", 429)
    uploads = request.files.getlist("images")
    from batch_images import MAX_BATCH_FILES, MAX_PAID_BATCH_FILES, build_batch
    from image_processing import ImageProcessError
    paid_order = batch_pass.active_order()
    if paid_order and not store.rate_limit("download", f"image-batch-pass:{paid_order}", 2):
        return _too_many("Too many Batch Pro requests. Please try again in a minute.", "batch-image-converter")
    max_files = MAX_PAID_BATCH_FILES if paid_order else MAX_BATCH_FILES
    if not 1 <= len(uploads) <= max_files:
        return _json_error(f"Choose between 1 and {max_files} images.", "invalid_batch")
    if not _image_slots.acquire(blocking=False):
        return _json_error("Image processing is busy. Please try again shortly.", "busy", 429)
    try:
        archive, details = build_batch(uploads, request.form.get("format", ""),
                                       request.form.get("quality"), request.form.get("width"), max_files=max_files)
    except ImageProcessError as exc:
        db.record_event("processing_failed", "unknown", "batch-image-converter")
        return _json_error(str(exc), "invalid_batch", 422)
    finally:
        _image_slots.release()
    db.record_event("batch_processed", "unknown", "batch-image-converter")
    response = send_file(archive, mimetype="application/zip", as_attachment=True,
                         download_name="savefromnet-images.zip")
    response.headers["X-SFN-Files"] = str(len(details["files"]))
    response.headers["X-SFN-Input-Bytes"] = str(details["input_bytes"])
    response.headers["X-SFN-Output-Bytes"] = str(details["output_bytes"])
    return response


@app.post("/api/analyze")
def api_analyze():
    if not _rate_limit(g.client_id, "analyze", 8):
        return _json_error("Too many analyses. Please try again in a minute.", "rate_limited", 429)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return _json_error("Send a URL in a JSON object.", "invalid_request")
    slug = data.get("tool") or "universal-video-downloader"
    tool = BY_SLUG.get(slug)
    if not tool:
        return _json_error("Unknown downloader tool.", "invalid_tool")
    try:
        detection = detect_url(data.get("url"))
        db.record_event("url_submitted", detection.platform, slug)
        db.record_event("platform_detected", detection.platform, slug)
        if tool.platform != "universal" and tool.platform != detection.platform:
            raise AnalysisError(f"Use a {tool.platform.title()} URL with this tool.", "wrong_platform")
        if detection.content_type not in tool.content_types:
            raise AnalysisError("This tool needs a different kind of link. Check the supported URLs below.", "wrong_content_type")
        if not _analysis_slots.acquire(blocking=False):
            return _json_error("Analysis capacity is busy. Please try again shortly.", "busy", 429)
        try:
            # Pass the submitted link so a Shorts or Reel link keeps its content type.
            media = _filter_formats(tool, analyze(data.get("url"), g.client_id))
        finally:
            _analysis_slots.release()
    except DetectError as exc:
        db.record_event("analysis_failed", "unknown", slug)
        return _json_error(str(exc), "invalid_url")
    except AnalysisError as exc:
        db.record_event("analysis_failed", detection.platform if "detection" in locals() else "unknown", slug)
        return _json_error(str(exc), exc.code, 422)
    db.record_event("analysis_successful", detection.platform, slug)
    media["tool"] = slug
    return jsonify(media)


def _transcript(data):
    if not _rate_limit(g.client_id, "transcript", 4):
        return _json_error("Too many transcript requests. Please try again in a minute.", "rate_limited", 429)
    if not isinstance(data, dict):
        return _json_error("Send one YouTube URL in a JSON object.", "invalid_request")
    if not _analysis_slots.acquire(blocking=False):
        return _json_error("Transcript processing is busy. Please try again shortly.", "busy", 429)
    try:
        transcript = get_transcript(data.get("url"), data.get("language"))
    except DetectError as exc:
        db.record_event("transcript_failed", "youtube", "youtube-to-transcript")
        return _json_error(str(exc), "invalid_url")
    except AnalysisError as exc:
        db.record_event("transcript_failed", "youtube", "youtube-to-transcript")
        return _json_error(str(exc), exc.code, 422)
    finally:
        _analysis_slots.release()
    db.record_event("transcript_successful", "youtube", "youtube-to-transcript")
    return jsonify(transcript)


@app.post("/api/transcript")
def api_transcript():
    return _transcript(request.get_json(silent=True) or {})


@app.route("/api/v1/youtube/transcript", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
def api_v1_transcript():
    """Public developer preview of the caption extractor (no API key)."""
    if request.method != "POST":
        return edge.json_response({"code": "method_not_allowed", "error": "Use POST to request a YouTube transcript."},
                                  405, {"Allow": "POST", "Cache-Control": "no-store"})
    data, error = developer_api.read_transcript_request()
    if error:
        return error
    response = _transcript(data)
    response = app.make_response(response)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/download")
def api_download():
    """Prepare the chosen format and stream progress, then the file (see downloader.py)."""
    if not _rate_limit(g.client_id, "download", 2):
        return _json_error("Too many downloads. Please try again in a minute.", "rate_limited", 429)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return _json_error("Send a selected format in a JSON object.", "invalid_request")
    try:
        url, platform, spec, _title = resolve(data.get("analysis_id", ""), data.get("format_id", ""), g.client_id)
    except AnalysisError as exc:
        return _json_error(str(exc), exc.code, 400)
    slug = data.get("tool") or "universal-video-downloader"
    if slug not in BY_SLUG:
        return _json_error("Unknown downloader tool.", "invalid_tool")
    if spec.get("engine") == "yt-dlp" and not downloader.ytdlp_available():
        return _json_error("The media extractor is unavailable. Please try later.", "server_error", 503)
    file_format = spec.get("extension", "")
    db.record_event("download_clicked", platform, slug, file_format)
    db.record_event("download_started", platform, slug, file_format)

    def completed():
        db.record_event("download_completed", platform, slug, file_format)

    response = Response(downloader.stream(url, spec, completed), mimetype="application/octet-stream")
    response.headers["X-SFN-Stream"] = "1"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["X-SFN-Format"] = file_format
    return response


@app.post("/api/event")
def api_event():
    if not _rate_limit(g.client_id, "event", 30):
        return _json_error("Too many events.", "rate_limited", 429)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or data.get("event") not in ("format_selected", "error_occurred", "tool_page_view", "download_failed"):
        return _json_error("Unknown event.", "invalid_event")
    tool = BY_SLUG.get(data.get("tool"))
    platform = data.get("platform")
    if not tool or platform not in (*PLATFORMS, "unknown") or (tool.platform != "universal" and tool.platform != platform):
        return _json_error("Invalid event context.", "invalid_event")
    db.record_event(data["event"], platform, tool.slug, str(data.get("format", ""))[:12])
    return jsonify({"ok": True})


@app.get("/api/metrics")
def api_metrics():
    admin_token = os.environ.get("ADMIN_METRICS_TOKEN", "")
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not admin_token or not hmac.compare_digest(supplied, admin_token):
        return _json_error("Not found.", "not_found", 404)
    return jsonify(db.metrics())


@app.get("/healthz")
def healthz():
    shared = store.get_store()
    return jsonify({"ok": True, "ytdlp": downloader.ytdlp_available(), **binaries.status(),
                    "store": "redis" if shared.persistent else "memory",
                    "signing_key": tokens.KEY_CONFIGURED,
                    "youtube_proxy": bool(os.environ.get("YOUTUBE_PROXY_URL")),
                    "limits": limits.as_context()})


@app.get("/robots.txt")
def robots():
    return Response(f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /healthz\nDisallow: /sw.js\nSitemap: {SITE_URL}/sitemap.xml\n", mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    pages = [SITE_URL + "/"] + [SITE_URL + tool.path for tool in TOOLS]
    pages += [SITE_URL + tool.path for tool in IMAGE_TOOLS]
    pages.append(SITE_URL + "/batch-image-converter")
    pages += [SITE_URL + "/guides"]
    pages += [SITE_URL + guide.path for guide in GUIDES]
    pages += [SITE_URL + page.path for page in PAGES if page.slug not in NOINDEX_SLUGS]
    pages += [SITE_URL + f"/{lang}" for lang in LANGUAGE_UI]
    pages += [SITE_URL + f"/{lang}/{slug}" for lang in LANGUAGE_UI for slug in PUBLISHED_SLUGS]
    # Language alternates are declared with <link rel="alternate" hreflang> in each
    # page's HTML, so the sitemap stays a plain URL list that every reader can parse.
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    lines += [f"  <url><loc>{xml_escape(url)}</loc></url>" for url in pages]
    lines.append("</urlset>")
    xml = "\n".join(lines) + "\n"
    return Response(xml, mimetype="application/xml", headers={"X-Robots-Tag": "noindex"})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
