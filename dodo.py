"""Dodo Payments helpers shared by Batch Pro and the Transcript API."""

import base64
import hashlib
import hmac
import os
import re
import secrets
import time
from urllib.parse import urlsplit

import requests


class DodoError(Exception):
    pass


def api_base():
    return "https://live.dodopayments.com" if os.environ.get("DODO_MODE") == "live" else "https://test.dodopayments.com"


def _headers():
    return {"Authorization": f"Bearer {os.environ.get('DODO_API_KEY', '')}"}


def get(path):
    try:
        response = requests.get(api_base() + path, headers=_headers(), timeout=10)
    except requests.RequestException as exc:
        raise DodoError("Dodo is unreachable.") from exc
    if response.status_code != 200:
        raise DodoError(f"Dodo lookup failed: {response.status_code}")
    return response.json()


def post(path, body=None):
    try:
        response = requests.post(api_base() + path, headers=_headers(), json=body, timeout=10)
    except requests.RequestException as exc:
        raise DodoError("Dodo is unreachable.") from exc
    if response.status_code not in (200, 201):
        raise DodoError(f"Dodo request failed: {response.status_code}")
    return response.json()


def dodo_url(value):
    """True for an https URL on dodopayments.com or one of its subdomains."""
    try:
        parts = urlsplit(value)
    except (TypeError, ValueError):
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "dodopayments.com" or host.endswith(".dodopayments.com"))


def verify_webhook(headers, secret, raw_body):
    """Standard Webhooks signature check, as Dodo sends it."""
    webhook_id = headers.get("webhook-id", "")
    timestamp = headers.get("webhook-timestamp", "")
    signatures = headers.get("webhook-signature", "").split(" ")
    if (not re.fullmatch(r"[-_A-Za-z0-9]{1,128}", webhook_id) or not re.fullmatch(r"\d{10}", timestamp)
            or abs(time.time() - int(timestamp)) > 300 or not (secret or "").startswith("whsec_")):
        return False
    try:
        key = base64.b64decode(secret[6:], validate=True)
    except ValueError:
        return False
    expected = hmac.new(key, f"{webhook_id}.{timestamp}.".encode() + raw_body, hashlib.sha256).digest()
    for entry in signatures:
        if not entry.startswith("v1,"):
            continue
        try:
            signature = base64.b64decode(entry[3:], validate=True)
        except ValueError:
            continue
        if len(signature) == 32 and hmac.compare_digest(signature, expected):
            return True
    return False


def random_token():
    """43-character URL-safe token, as the Worker made them."""
    return secrets.token_urlsafe(32)


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def now_ms():
    return int(time.time() * 1000)
