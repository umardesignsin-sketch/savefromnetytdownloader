import os

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

# Where finished files land. Override with DOWNLOAD_DIR on the server.
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", os.path.join(BASE_DIR, "downloads"))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "history.db"))

# Absolute path to the yt-dlp binary (use the venv one on a VPS).
YTDLP_BIN = os.environ.get("YTDLP_BIN", "yt-dlp")

# Hard ceiling so one job can't hang a worker forever (seconds).
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", "1800"))

# Keep finished job metadata in memory for this long (seconds).
JOB_TTL = int(os.environ.get("JOB_TTL", "3600"))

MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "3"))
# Jobs that may wait for a free slot instead of being refused as busy.
MAX_QUEUED_JOBS = int(os.environ.get("MAX_QUEUED_JOBS", "4"))
# How long a queued job waits for a slot before it fails (seconds).
QUEUE_WAIT = int(os.environ.get("QUEUE_WAIT", "600"))
MAX_FILESIZE = os.environ.get("MAX_FILESIZE", "512M")

# YouTube asks data-center IPs (such as the Cloudflare container) to sign in,
# so YouTube requests go through a residential proxy when one is configured,
# e.g. http://user:pass@host:port. Other platforms connect directly. The media
# itself must use the same proxy, because YouTube ties stream URLs to the IP
# that fetched them.
YOUTUBE_PROXY_URL = os.environ.get("YOUTUBE_PROXY_URL", "").strip()
YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def youtube_proxy_args(url):
    """yt-dlp arguments that route a YouTube URL through YOUTUBE_PROXY_URL."""
    if not YOUTUBE_PROXY_URL or not isinstance(url, str):
        return []
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS):
        return ["--proxy", YOUTUBE_PROXY_URL]
    return []

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
