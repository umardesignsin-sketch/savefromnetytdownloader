"""Site-wide endpoints that the Cloudflare Worker used to answer itself:
the consent region, visitor beacons, the analytics dashboard and the
Transcript API developer dashboard."""

import json
import os
from pathlib import Path

from flask import Blueprint, Response, request

import config
import edge
import store
import visitor_analytics

bp = Blueprint("platform", __name__)
BASE = Path(__file__).resolve().parent
DASHBOARD_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src 'self'; "
                 "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
DEVELOPER_CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
                 "img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


def _raw(name):
    return (BASE / "templates" / "raw" / name).read_text(encoding="utf-8")


def _html(body, csp):
    return Response(body, headers={**edge.PRIVATE_HEADERS, "Content-Type": "text/html; charset=utf-8",
                                   "Content-Security-Policy": csp})


def _challenge():
    return Response("Sign in to view SaveFromNet analytics.", 401, headers={
        **edge.PRIVATE_HEADERS, "WWW-Authenticate": 'Basic realm="SaveFromNet analytics", charset="UTF-8"'})


def _analytics_ready():
    # A memory store would count each instance's visitors separately.
    return store.get_store().persistent or not config.ON_VERCEL


@bp.get("/developers")
@bp.get("/developers/")
def developers():
    return _html(_raw("developer_dashboard.html"), DEVELOPER_CSP)


@bp.get("/analytics")
@bp.get("/analytics/")
def analytics_dashboard():
    if not edge.dashboard_authorized():
        return _challenge()
    return _html(_raw("analytics_dashboard.html"), DASHBOARD_CSP)


@bp.get("/api/analytics")
def analytics_stats():
    if not edge.dashboard_authorized():
        return _challenge()
    if not _analytics_ready():
        return edge.json_response({"error": "Analytics needs the Redis store."}, 503)
    try:
        return edge.json_response(visitor_analytics.stats())
    except store.StoreError:
        return edge.json_response({"error": "Analytics is unavailable."}, 503)


@bp.get("/api/analytics/world")
def analytics_world():
    if not edge.dashboard_authorized():
        return _challenge()
    world = json.loads((BASE / "data" / "analytics-world.json").read_text(encoding="utf-8"))
    return edge.json_response(world)


@bp.get("/api/consent-region")
def consent_region():
    return edge.json_response({"required": edge.consent_required(edge.country())})


@bp.post("/api/visit")
def visit():
    if not edge.same_origin():
        return Response("Forbidden", 403)
    secret = os.environ.get("VISITOR_HASH_KEY", "")
    if not secret or not _analytics_ready():
        return Response("Analytics unavailable", 503)
    if not store.rate_limit("event", f"visit:{edge.client_ip()}", 30):
        return Response("Too many visits", 429)
    body = request.get_json(silent=True) if (request.content_length or 0) <= 4096 else None
    kind = body.get("kind") if isinstance(body, dict) else None
    if kind not in ("page", "heartbeat"):
        return Response("Invalid visit", 400)
    try:
        visitor_analytics.record(edge.visitor_hash(secret), edge.country(), kind)
    except store.StoreError:
        return Response("Analytics unavailable", 503)
    return Response(status=204)
