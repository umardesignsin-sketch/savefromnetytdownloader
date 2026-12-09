import os
import tempfile
import unittest
from unittest.mock import patch

_tmp = tempfile.TemporaryDirectory()
os.environ.setdefault("DB_PATH", os.path.join(_tmp.name, "proxy-test.db"))
os.environ.setdefault("DOWNLOAD_DIR", os.path.join(_tmp.name, "downloads"))

import config  # noqa: E402
from extractors import service  # noqa: E402

PROXY = "http://user:pass@proxy.example:8000"


class YouTubeProxyTests(unittest.TestCase):
    def test_no_proxy_configured_adds_nothing(self):
        with patch.object(config, "YOUTUBE_PROXY_URL", ""):
            self.assertEqual(config.youtube_proxy_args("https://www.youtube.com/watch?v=aqz-KE-bpKQ"), [])

    def test_only_youtube_hosts_use_the_proxy(self):
        with patch.object(config, "YOUTUBE_PROXY_URL", PROXY):
            for url in ("https://www.youtube.com/watch?v=aqz-KE-bpKQ", "https://youtu.be/aqz-KE-bpKQ",
                        "https://m.youtube.com/shorts/aqz-KE-bpKQ", "https://music.youtube.com/watch?v=aqz-KE-bpKQ"):
                self.assertEqual(config.youtube_proxy_args(url), ["--proxy", PROXY], url)
            for url in ("https://www.tiktok.com/@a/video/1", "https://notyoutube.com/watch",
                        "https://youtube.com.evil.example/x", None):
                self.assertEqual(config.youtube_proxy_args(url), [], url)

    def test_youtube_analysis_passes_proxy_to_yt_dlp(self):
        detection = service.detect_url("https://www.youtube.com/watch?v=aqz-KE-bpKQ")
        with patch.object(config, "YOUTUBE_PROXY_URL", PROXY),                 patch.object(service, "_run", side_effect=service.AnalysisError("stop")) as run:
            with self.assertRaises(service.AnalysisError):
                service._yt_analyze(detection)
        command = run.call_args.args[0]
        self.assertIn("--proxy", command)
        self.assertEqual(command[command.index("--proxy") + 1], PROXY)
        self.assertLess(command.index("--proxy"), command.index("--"))


if __name__ == "__main__":
    unittest.main()
