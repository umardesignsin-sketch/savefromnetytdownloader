"""Signed, self-contained tokens.

Vercel may send the analysis request and the download request to different
function instances, so an analysis cannot live in one process's memory. The
format choices travel to the browser inside a signed token instead; the server
trusts a token only when its signature, purpose, owner and expiry all match.

DOWNLOAD_SIGNING_KEY must be set (to the same value) for every instance.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import zlib

_configured = os.environ.get("DOWNLOAD_SIGNING_KEY", "").encode()
KEY_CONFIGURED = bool(_configured)
if not KEY_CONFIGURED:
    logging.warning("DOWNLOAD_SIGNING_KEY is not set; tokens work only within this process.")
_KEY = _configured or secrets.token_bytes(32)


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(purpose, body):
    return hmac.new(_KEY, purpose.encode() + b"." + body.encode(), hashlib.sha256).digest()[:24]


def sign(purpose, payload, ttl):
    data = dict(payload, exp=int(time.time()) + int(ttl))
    body = _b64(zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 9))
    return f"{body}.{_b64(_signature(purpose, body))}"


def verify(purpose, token, max_length=8192):
    """Return the payload of a valid, unexpired token, else None."""
    if not isinstance(token, str) or not 3 <= len(token) <= max_length or token.count(".") != 1:
        return None
    body, signature = token.split(".")
    try:
        if not hmac.compare_digest(_unb64(signature), _signature(purpose, body)):
            return None
        data = json.loads(zlib.decompress(_unb64(body), bufsize=65536))
    except (ValueError, zlib.error, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("exp"), int) or data["exp"] < time.time():
        return None
    return data
