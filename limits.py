"""Upload, download and time limits, kept in one place.

Vercel Functions accept request bodies up to 4.5 MB. Pro projects can turn on
large request bodies (up to 20 MiB); set SFN_MAX_REQUEST_MB=20 there and
rebuild. Page copy, browser checks and server checks all read these values.

The download ceiling is bounded by the function's writable /tmp space: a merged
video needs room for its video part, its audio part and the finished file.
Page copy states this figure as text, so update the copy when you change it
(tests/test_vercel.py checks that they agree).
"""

import math
import os

MB = 1024 * 1024


def _number(name, default):
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return float(default)
    return value if value > 0 else float(default)


MAX_REQUEST_MB = _number("SFN_MAX_REQUEST_MB", 4.5)
# Keep room for multipart boundaries and form fields; never exceed the
# original service limits.
_USABLE_MB = max(1, math.floor(MAX_REQUEST_MB - 0.4))
IMAGE_UPLOAD_MB = min(8, _USABLE_MB)
MEDIA_UPLOAD_MB = min(16, _USABLE_MB)
BATCH_UPLOAD_MB = min(20, _USABLE_MB)

IMAGE_UPLOAD_BYTES = IMAGE_UPLOAD_MB * MB
MEDIA_UPLOAD_BYTES = MEDIA_UPLOAD_MB * MB
BATCH_UPLOAD_BYTES = BATCH_UPLOAD_MB * MB
# Largest body the API accepts at all (the batch form plus its fields).
MAX_BODY_BYTES = BATCH_UPLOAD_BYTES + 512 * 1024

DOWNLOAD_MB = int(_number("SFN_MAX_DOWNLOAD_MB", 200))
DOWNLOAD_BYTES = DOWNLOAD_MB * MB

# Must match maxDuration for api/index.py in vercel.json.
FUNCTION_MAX_DURATION = int(_number("SFN_FUNCTION_MAX_DURATION", 300))
# A download must finish preparing early enough to send the file back.
DOWNLOAD_PREPARE_TIMEOUT = max(60, int(FUNCTION_MAX_DURATION * 0.6))


def as_context():
    """Values the page templates and browser scripts use."""
    return {
        "image_mb": IMAGE_UPLOAD_MB,
        "media_mb": MEDIA_UPLOAD_MB,
        "batch_mb": BATCH_UPLOAD_MB,
        "download_mb": DOWNLOAD_MB,
    }
