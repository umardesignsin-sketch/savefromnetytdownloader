"""Request checks that used to run in the Cloudflare Worker.

Vercel puts the visitor's address in x-vercel-forwarded-for / x-real-ip and
their country in x-vercel-ip-country; outside Vercel (local runs, tests) the
socket address is used and the country is unknown.
"""

import base64
import hashlib
import hmac
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from flask import jsonify, request

# Google Analytics needs prior consent here: the UK, the 27 EU member states and
# the rest of the EEA. An unknown location is treated as needing consent.
CONSENT_COUNTRIES = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE",
    "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE",
    "IS", "LI", "NO", "GB",
}
PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex, nofollow"}


def client_ip():
    for header in ("x-vercel-forwarded-for", "x-real-ip", "x-forwarded-for"):
        value = request.headers.get(header, "")
        if value:
            return value.split(",")[0].strip()[:64] or "unknown"
    return request.remote_addr or "unknown"


def country():
    value = request.headers.get("x-vercel-ip-country", "").upper()
    return value if re.fullmatch(r"[A-Z]{2}", value) else "XX"


def consent_required(code):
    return not re.fullmatch(r"[A-Z]{2}", code or "") or code in ("XX", "T1") or code in CONSENT_COUNTRIES


def origin():
    """This request's own origin, as the browser sends it in Origin."""
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme).split(",")[0].strip()
    return f"{scheme if scheme in ('http', 'https') else 'https'}://{request.host}"


def same_origin(required=False):
    """Allow requests without Origin (unless required); reject foreign ones."""
    sent = request.headers.get("Origin")
    if not sent:
        return not required
    try:
        parts = urlsplit(sent)
    except ValueError:
        return False
    return parts.netloc == request.host and parts.scheme in ("https", "http")


def json_response(data, status=200, headers=None):
    response = jsonify(data)
    response.status_code = status
    for key, value in {**PRIVATE_HEADERS, **(headers or {})}.items():
        response.headers[key] = value
    return response


def dashboard_authorized():
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    header = request.headers.get("Authorization", "")
    if not password or not header.startswith("Basic ") or len(header) > 500:
        return False
    try:
        decoded = base64.b64decode(header[6:], validate=True).decode()
    except (ValueError, UnicodeDecodeError):
        return False
    return hmac.compare_digest(decoded.encode(), f"admin:{password}".encode())


def visitor_hash(secret):
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    agent = request.headers.get("User-Agent", "")[:256]
    return hmac.new(secret.encode(), f"{day}|{client_ip()}|{agent}".encode(), hashlib.sha256).hexdigest()
