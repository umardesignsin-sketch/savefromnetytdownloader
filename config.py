import os
import tempfile

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
ON_VERCEL = bool(os.environ.get("VERCEL"))

# Downloads are prepared in a private folder per request and deleted as soon
# as the file has been sent. On Vercel only /tmp is writable.
WORK_DIR = os.environ.get("WORK_DIR", os.path.join(tempfile.gettempdir(), "savefromnet"))
# Local aggregate events when Redis is not configured.
DB_PATH = os.environ.get("DB_PATH", os.path.join(WORK_DIR if ON_VERCEL else BASE_DIR, "history.db"))

# Concurrent downloads in one function instance. Vercel adds instances under
# load; this only stops one instance from running out of /tmp or CPU.
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "2"))
# How long a download waits for a free slot in its instance (seconds).
QUEUE_WAIT = int(os.environ.get("QUEUE_WAIT", "20"))

# YouTube asks data-center IPs (such as Vercel's) to sign in, so YouTube
# requests go through a residential proxy when one is configured, e.g.
# http://user:pass@host:port. Other platforms connect directly. The media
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


os.makedirs(WORK_DIR, exist_ok=True)
