"""Contracts for the Vercel deployment: stateless downloads, the shared store
that replaced Durable Objects, payments, limits and vercel.json."""

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch

_tmp = tempfile.TemporaryDirectory()
os.environ.setdefault("DB_PATH", str(Path(_tmp.name) / "vercel.db"))

import batch_pass  # noqa: E402
import developer_api  # noqa: E402
import dodo  # noqa: E402
import downloader  # noqa: E402
import limits  # noqa: E402
import media_processing  # noqa: E402
import store  # noqa: E402
import tokens  # noqa: E402
import visitor_analytics  # noqa: E402
from app import app  # noqa: E402
from extractors import AnalysisError  # noqa: E402
from extractors.service import ANALYSIS_PURPOSE  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SITE = "https://savefromnet.fun"


def signed_webhook(secret, body, valid=True, age=0):
    payload = json.dumps(body).encode()
    stamp = str(int(time.time()) - age)
    digest = hmac.new(base64.b64decode(secret[6:]), f"msg_test.{stamp}.".encode() + payload, hashlib.sha256).digest()
    signature = base64.b64encode(digest).decode() if valid else "bad"
    return payload, {"webhook-id": "msg_test", "webhook-timestamp": stamp, "webhook-signature": f"v1,{signature}"}


def fake_prepare(content=b"x" * 300_000, error=None, seen=None):
    def prepare(url, spec, out_dir, timeout=None):
        if seen is not None:
            seen.append(out_dir)
        yield {"status": "downloading", "stage": "Downloading", "percent": 50.0}
        if error:
            yield {"status": "error", "error": error}
            return
        path = Path(out_dir) / "Clip title.mp4"
        path.write_bytes(content)
        yield {"status": "done", "path": str(path), "size": len(content), "title": "Clip title"}
    return prepare


def split_stream(raw):
    events = []
    while raw:
        line, _, rest = raw.partition(b"\n")
        event = json.loads(line)
        events.append(event)
        raw = rest
        if event["status"] in ("done", "error"):
            break
    return events, raw


class SharedStoreCase(unittest.TestCase):
    def setUp(self):
        self._previous_store = store.get_store()
        store.set_store(store.MemoryStore(persistent=True))

    def tearDown(self):
        store.set_store(self._previous_store)


class TokenTests(unittest.TestCase):
    def test_signed_payload_round_trips_and_rejects_tampering(self):
        token = tokens.sign("analysis", {"u": "https://youtu.be/x", "s": {"a": 1}}, 60)
        self.assertEqual(tokens.verify("analysis", token)["u"], "https://youtu.be/x")
        self.assertIsNone(tokens.verify("other", token))
        self.assertIsNone(tokens.verify("analysis", token[:-2] + ("AA" if token[-2:] != "AA" else "BB")))
        self.assertIsNone(tokens.verify("analysis", tokens.sign("analysis", {"u": "x"}, -1)))
        self.assertIsNone(tokens.verify("analysis", "not-a-token"))


class DownloadStreamTests(unittest.TestCase):
    def test_progress_lines_then_exact_file_bytes_and_cleanup(self):
        content = os.urandom(700_000)
        seen = []
        finished = []
        with patch.object(downloader, "prepare", fake_prepare(content, seen=seen)):
            raw = b"".join(downloader.stream("https://youtu.be/x", {"extension": "mp4"}, lambda: finished.append(1)))
        events, body = split_stream(raw)
        self.assertEqual(events[0]["status"], "downloading")
        done = events[-1]
        self.assertEqual(done["status"], "done")
        self.assertEqual((done["filename"], done["size"], done["mime"]), ("Clip title.mp4", len(content), "video/mp4"))
        self.assertEqual(body, content)
        self.assertEqual(finished, [1])
        self.assertFalse(Path(seen[0]).exists(), "the work directory must be deleted")

    def test_failure_ends_with_an_error_line_and_no_bytes(self):
        seen = []
        with patch.object(downloader, "prepare", fake_prepare(error="Source refused", seen=seen)):
            raw = b"".join(downloader.stream("https://youtu.be/x", {"extension": "mp4"}))
        events, body = split_stream(raw)
        self.assertEqual(events[-1], {"status": "error", "error": "Source refused"})
        self.assertEqual(body, b"")
        self.assertFalse(Path(seen[0]).exists())

    def test_route_only_serves_the_browser_that_analyzed(self):
        owner = "o" * 43
        analysis = tokens.sign(ANALYSIS_PURPOSE, {"o": owner, "u": "https://youtu.be/x", "p": "youtube", "t": "Clip",
                                                  "s": {"f1": {"engine": "test", "extension": "mp4"}}}, 600)
        request = {"analysis_id": analysis, "format_id": "f1", "tool": "youtube-video-downloader"}
        outsider = app.test_client()
        outsider.set_cookie("client_id", "p" * 43)
        self.assertEqual(outsider.post("/api/download", json=request).json["code"], "expired")
        browser = app.test_client()
        browser.set_cookie("client_id", owner)
        self.assertEqual(browser.post("/api/download", json={**request, "format_id": "f2"}).json["code"], "invalid_format")
        with patch.object(downloader, "prepare", fake_prepare(b"abc")):
            response = browser.post("/api/download", json=request)
            raw = response.get_data()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-SFN-Stream"], "1")
        self.assertEqual(split_stream(raw)[1], b"abc")


class AsgiEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("vercel_entry", ROOT / "api" / "index.py")
        cls.entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.entry)

    def run_app(self, scope, body=b""):
        sent = []
        incoming = [{"type": "http.request", "body": body, "more_body": False}] if scope["type"] == "http" else [
            {"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

        async def receive():
            return incoming.pop(0) if incoming else {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        asyncio.run(self.entry.app(scope, receive, send))
        return sent

    def http_scope(self, method, path, headers=()):
        return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                "scheme": "https", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
                "headers": [(b"host", b"savefromnet.fun"), *headers], "client": ("198.51.100.7", 4000),
                "server": ("savefromnet.fun", 443)}

    def test_lifespan_is_acknowledged(self):
        sent = self.run_app({"type": "lifespan", "asgi": {"version": "3.0"}})
        self.assertEqual([m["type"] for m in sent], ["lifespan.startup.complete", "lifespan.shutdown.complete"])

    def test_download_reaches_the_platform_as_several_body_chunks(self):
        owner = "q" * 43
        analysis = tokens.sign(ANALYSIS_PURPOSE, {"o": owner, "u": "https://youtu.be/x", "p": "youtube", "t": "Clip",
                                                  "s": {"f1": {"engine": "test", "extension": "mp4"}}}, 600)
        body = json.dumps({"analysis_id": analysis, "format_id": "f1", "tool": "youtube-video-downloader"}).encode()
        scope = self.http_scope("POST", "/api/download", [(b"content-type", b"application/json"),
                                                          (b"content-length", str(len(body)).encode()),
                                                          (b"cookie", f"client_id={owner}".encode())])
        previous = store.get_store()
        store.set_store(store.MemoryStore())
        try:
            with patch.object(downloader, "prepare", fake_prepare(b"z" * 600_000)):
                sent = self.run_app(scope, body)
        finally:
            store.set_store(previous)
        start = sent[0]
        self.assertEqual(start["status"], 200)
        chunks = [m for m in sent if m["type"] == "http.response.body" and m.get("body")]
        self.assertGreater(len(chunks), 2, "the response must be streamed, not buffered")
        self.assertEqual(split_stream(b"".join(m["body"] for m in chunks))[1], b"z" * 600_000)


class BatchPassTests(SharedStoreCase):
    env = {"BATCH_PASS_ENABLED": "true", "DODO_API_KEY": "test-key", "DODO_BATCH_PRODUCT_ID": "pdt_batch",
           "DODO_WEBHOOK_SECRET": "whsec_" + base64.b64encode(b"a" * 32).decode(), "DODO_MODE": "test"}

    def test_checkout_signed_fulfillment_recovery_and_refund(self):
        state = {"product": "pdt_batch"}

        def fake_post(path, body=None):
            self.assertEqual(path, "/checkouts")
            self.assertEqual(body["product_cart"][0]["product_id"], "pdt_batch")
            state["order"] = body["metadata"]["batch_order_id"]
            return {"session_id": "cks_test123", "checkout_url": "https://test.checkout.dodopayments.com/session/cks_test123"}

        def fake_get(path):
            self.assertIn("/payments/", path)
            return {"payment_id": "pay_test123", "status": "succeeded", "metadata": {"batch_order_id": state["order"]},
                    "checkout_session_id": "cks_test123", "product_cart": [{"product_id": state["product"], "quantity": 1}]}

        def webhook(body, valid=True):
            payload, headers = signed_webhook(self.env["DODO_WEBHOOK_SECRET"], body, valid)
            return app.test_client().post("/api/batch-pass/webhook", data=payload, headers=headers, base_url=SITE)

        def status(client):
            return client.get("/api/batch-pass/status", base_url=SITE).json

        paid_event = {"type": "payment.succeeded", "data": {"payment_id": "pay_test123"}}
        with patch.dict(os.environ, self.env), patch.object(dodo, "post", fake_post), patch.object(dodo, "get", fake_get):
            browser = app.test_client()
            checkout = browser.post("/api/batch-pass/checkout", headers={"Origin": SITE}, base_url=SITE)
            self.assertEqual(checkout.status_code, 200)
            self.assertEqual(checkout.json["checkoutUrl"], "https://test.checkout.dodopayments.com/session/cks_test123")
            self.assertTrue(status(browser)["pending"])
            self.assertEqual(webhook(paid_event, valid=False).status_code, 400)
            self.assertFalse(status(browser)["active"])
            state["product"] = "pdt_other"
            self.assertEqual(webhook(paid_event).status_code, 200)
            self.assertFalse(status(browser)["active"])
            state["product"] = "pdt_batch"
            self.assertEqual(webhook(paid_event).status_code, 200)
            self.assertTrue(status(browser)["active"])
            self.assertEqual(status(browser)["paidFiles"], 10)
            code = browser.post("/api/batch-pass/recovery", headers={"Origin": SITE}, base_url=SITE).json["recoveryCode"]
            self.assertRegex(code, r"^[a-f0-9]{32}\.[A-Za-z0-9_-]{43}$")
            other = app.test_client()
            self.assertEqual(other.post("/api/batch-pass/redeem", json={"code": code}, headers={"Origin": SITE},
                                        base_url=SITE).status_code, 200)
            self.assertTrue(status(other)["active"])
            self.assertEqual(webhook({"type": "refund.succeeded", "data": {"payment_id": "pay_test123"}}).status_code, 200)
            self.assertFalse(status(browser)["active"])
            self.assertFalse(status(other)["active"])
        record = store.get_json(f"bp:{state['order']}")
        self.assertNotIn(code.split(".")[1], json.dumps(record))

    def test_stale_webhook_is_rejected(self):
        payload, headers = signed_webhook(self.env["DODO_WEBHOOK_SECRET"], {"type": "payment.succeeded"}, age=1000)
        self.assertFalse(dodo.verify_webhook(headers, self.env["DODO_WEBHOOK_SECRET"], payload))

    def test_unconfigured_without_a_shared_store(self):
        store.set_store(store.MemoryStore())
        with patch.dict(os.environ, self.env):
            self.assertFalse(batch_pass.configured())
            self.assertEqual(app.test_client().post("/api/batch-pass/webhook", data=b"{}").status_code, 503)


class DeveloperApiTests(SharedStoreCase):
    env = {"DODO_MODE": "test", "DODO_API_KEY": "test", "DODO_TRANSCRIPT_PRODUCT_ID": "pdt_transcript",
           "DODO_TRANSCRIPT_WEBHOOK_SECRET": "whsec_" + base64.b64encode(b"b" * 32).decode()}

    def test_paid_api_activates_after_signed_payment_meters_successes_and_rotates_keys(self):
        now = datetime.now(timezone.utc)
        state = {"product": "pdt_transcript", "started": (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                 "ends": (now + timedelta(days=25)).isoformat().replace("+00:00", "Z")}

        def fake_post(path, body=None):
            if path == "/checkouts":
                self.assertEqual(body["product_cart"][0]["product_id"], "pdt_transcript")
                state["id"] = body["metadata"]["transcript_account_id"]
                return {"session_id": "cks_test123", "checkout_url": "https://test.checkout.dodopayments.com/session/cks_test123"}
            if "/customer-portal/session" in path:
                return {"link": "https://test.dodopayments.com/portal/test123"}
            raise AssertionError(path)

        def fake_get(path):
            if "/payments/" in path:
                return {"payment_id": "pay_test123", "status": "succeeded", "subscription_id": "sub_test123",
                        "checkout_session_id": "cks_test123", "product_cart": None, "total_amount": 500,
                        "is_update_payment_method": False}
            if "/subscriptions/" in path:
                return {"subscription_id": "sub_test123", "status": "active", "product_id": state["product"], "quantity": 1,
                        "customer": {"customer_id": "cus_test123"}, "metadata": {"transcript_account_id": state["id"]},
                        "previous_billing_date": state["started"], "next_billing_date": state["ends"]}
            raise AssertionError(path)

        def webhook(valid=True):
            payload, headers = signed_webhook(self.env["DODO_TRANSCRIPT_WEBHOOK_SECRET"],
                                              {"type": "payment.succeeded", "data": {"payment_id": "pay_test123"}}, valid)
            return app.test_client().post("/api/developer/webhook", data=payload, headers=headers, base_url=SITE)

        upstream = {"ok": True}

        def fake_transcript(url, language=None):
            if not upstream["ok"]:
                raise AnalysisError("No captions", "no_captions")
            return {"segments": [{"start_ms": 0, "end_ms": 1000, "text": "hi"}]}

        def call(key):
            return app.test_client().post("/api/v2/youtube/transcript", json={"url": "https://youtu.be/PRU2ShMzQRg"},
                                          headers={"Authorization": f"Bearer {key}"}, base_url=SITE)

        with patch.dict(os.environ, self.env), patch.object(dodo, "post", fake_post), patch.object(dodo, "get", fake_get), \
                patch.object(developer_api, "get_transcript", fake_transcript):
            browser = app.test_client()
            self.assertEqual(browser.post("/api/developer/checkout", headers={"Origin": SITE}, base_url=SITE).status_code, 200)
            status = lambda: browser.get("/api/developer/status", base_url=SITE).json
            self.assertFalse(status()["active"])
            self.assertEqual(webhook(valid=False).status_code, 400)
            self.assertFalse(status()["active"])
            state["product"] = "wrong_product"
            self.assertEqual(webhook().status_code, 200)
            self.assertFalse(status()["active"])
            state["product"] = "pdt_transcript"
            self.assertEqual(webhook().status_code, 200)
            self.assertTrue(status()["active"])
            portal = browser.post("/api/developer/portal", headers={"Origin": SITE}, base_url=SITE)
            self.assertEqual(portal.status_code, 200)
            self.assertRegex(portal.json["portalUrl"], r"dodopayments\.com")
            key = browser.post("/api/developer/key", headers={"Origin": SITE}, base_url=SITE).json["apiKey"]
            self.assertRegex(key, r"^sfn_[a-f0-9]{32}_[A-Za-z0-9_-]{43}$")
            self.assertEqual(call(key).status_code, 200)
            upstream["ok"] = False
            self.assertEqual(call(key).status_code, 422)
            self.assertEqual(status()["used"], 1)
            rotated = browser.post("/api/developer/key", headers={"Origin": SITE}, base_url=SITE).json["apiKey"]
            self.assertEqual(call(key).status_code, 401)
            upstream["ok"] = True
            self.assertEqual(call(rotated).status_code, 200)
            self.assertEqual(status()["used"], 2)
        account = store.get_json(f"dev:{state['id']}")
        self.assertEqual(len(account["keyHash"]), 64)
        self.assertNotIn(rotated, json.dumps(account))
        self.assertNotIn("PRU2ShMzQRg", json.dumps(account))

    def test_quota_and_concurrency_reservations(self):
        account_id = "a" * 32
        key_hash = dodo.token_hash(f"sfn_{account_id}_{'b' * 43}")
        now = dodo.now_ms()
        store.set_json(f"dev:{account_id}", {
            "ownerHash": dodo.token_hash("owner"), "keyHash": key_hash, "status": "active", "sessionIds": ["cks_test123"],
            "subscriptionId": "sub_test123", "periodStart": now - 1000, "periodEnd": now + 86_400_000, "used": 999,
            "pending": {}, "minute": 0, "calls": 0})
        send = lambda action, body: developer_api.call(account_id, action, body)[1]
        self.assertEqual(send("reserve", {"keyHash": key_hash, "reservation": "one"}), 200)
        self.assertEqual(send("reserve", {"keyHash": key_hash, "reservation": "two"}), 429)
        self.assertEqual(send("settle", {"reservation": "one", "success": False}), 200)
        self.assertEqual(send("reserve", {"keyHash": key_hash, "reservation": "two"}), 200)
        self.assertEqual(send("settle", {"reservation": "two", "success": True}), 200)
        self.assertEqual(send("reserve", {"keyHash": key_hash, "reservation": "three"}), 429)
        self.assertEqual(send("sync", {"subscriptionId": "sub_test123", "status": "active", "paymentConfirmed": True,
                                       "periodStart": now + 1000, "periodEnd": now + 30 * 86_400_000}), 200)
        self.assertEqual(store.get_json(f"dev:{account_id}")["used"], 0)
        self.assertEqual(send("reserve", {"keyHash": key_hash, "reservation": "four"}), 200)
        self.assertEqual(send("sync", {"subscriptionId": "sub_test123", "status": "on_hold"}), 200)
        self.assertEqual(send("reserve", {"keyHash": key_hash, "reservation": "five"}), 403)


class SharedLimitAndVisitorTests(SharedStoreCase):
    def test_per_ip_limit_is_shared_across_browsers(self):
        headers = {"x-vercel-forwarded-for": "203.0.113.9"}
        codes = [app.test_client().post("/api/event", json={}, headers=headers).status_code for _ in range(31)]
        self.assertEqual(codes[:30], [400] * 30)
        self.assertEqual(codes[30], 429)

    def test_local_loopback_is_not_limited_off_vercel(self):
        codes = {app.test_client().post("/api/event", json={}).status_code for _ in range(35)}
        self.assertEqual(codes, {400})

    def test_visitor_counts_by_country_without_raw_addresses(self):
        now = dodo.now_ms()
        visitor_analytics.record("hash-one", "IN", "page", now)
        visitor_analytics.record("hash-one", "IN", "heartbeat", now)
        visitor_analytics.record("hash-two", "US", "page", now - 60 * 60 * 1000)
        stats = visitor_analytics.stats(now)
        self.assertEqual((stats["visitorsToday"], stats["pageViewsToday"]), (2, 2))
        self.assertEqual(stats["liveVisitors"], 1)
        self.assertEqual({c["country"]: c["visitors"] for c in stats["countries"]}, {"IN": 1, "US": 1})

    @patch.dict(os.environ, {"VISITOR_HASH_KEY": "test-visitor-key"})
    def test_visit_signal_uses_the_platform_country(self):
        response = app.test_client().post("/api/visit", json={"kind": "page", "country": "FR"},
                                          headers={"x-vercel-ip-country": "DE", "Origin": SITE,
                                                   "x-vercel-forwarded-for": "203.0.113.10"}, base_url=SITE)
        self.assertIn(response.status_code, (200, 204))
        countries = [c["country"] for c in visitor_analytics.stats()["countries"]]
        self.assertEqual(countries, ["DE"])


class MediaProbeTests(unittest.TestCase):
    def test_reads_container_duration_and_streams_from_ffmpeg_output(self):
        stderr = (b"Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clip.mp4':\n  Metadata:\n    major_brand     : isom\n"
                  b"  Duration: 00:01:05.04, start: 0.000000, bitrate: 1234 kb/s\n"
                  b"  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(progressive), "
                  b"1280x720 [SAR 1:1 DAR 16:9], 1000 kb/s, 30 fps (default)\n"
                  b"  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 128 kb/s\n"
                  b"At least one output file must be specified\n")
        result = type("Result", (), {"stderr": stderr, "returncode": 1})()
        with patch.object(media_processing.subprocess, "run", return_value=result):
            info = media_processing.probe("clip.mp4", "ffmpeg")
        self.assertEqual(info["format"]["format_name"], "mov,mp4,m4a,3gp,3g2,mj2")
        self.assertAlmostEqual(info["format"]["duration"], 65.04)
        self.assertEqual(info["streams"], [{"codec_type": "video", "width": 1280, "height": 720}, {"codec_type": "audio"}])

    def test_undecodable_input_is_rejected(self):
        result = type("Result", (), {"stderr": b"clip.mp4: Invalid data found when processing input\n", "returncode": 1})()
        with patch.object(media_processing.subprocess, "run", return_value=result):
            with self.assertRaises(media_processing.MediaProcessError):
                media_processing.probe("clip.mp4", "ffmpeg")


class VercelConfigTests(unittest.TestCase):
    config = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))

    def test_every_dynamic_route_is_rewritten_to_the_function(self):
        sources = {rule["source"] for rule in self.config["rewrites"]}
        self.assertTrue(all(rule["destination"] == "/api/index" for rule in self.config["rewrites"]))
        self.assertIn("/api/:path*", sources)
        for path in ("/analytics", "/developers", "/healthz"):
            self.assertIn(path, sources)
        for rule in app.url_map.iter_rules():
            if rule.rule.startswith("/api/"):
                continue
            if rule.endpoint.split(".")[0] in ("platform_routes",):
                self.assertIn(rule.rule, sources)

    def test_function_settings_match_the_limits(self):
        function = self.config["functions"]["api/index.py"]
        self.assertEqual(function["maxDuration"], limits.FUNCTION_MAX_DURATION)
        self.assertIsNone(self.config["framework"])
        self.assertEqual(self.config["outputDirectory"], "dist")
        requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        for package in ("asgiref", "imageio-ffmpeg", "deno", "yt-dlp"):
            self.assertIn(package, requirements)
        self.assertNotIn("gunicorn", requirements)

    def test_www_redirects_to_the_apex(self):
        www = [rule for rule in self.config["redirects"] if rule.get("has")]
        self.assertEqual(www, [{"source": "/:path*", "has": [{"type": "host", "value": "www.savefromnet.fun"}],
                                "destination": "https://savefromnet.fun/:path*", "statusCode": 301}])

    def test_security_headers_apply_site_wide(self):
        site_wide = next(rule for rule in self.config["headers"] if rule["source"] == "/(.*)")
        names = {header["key"] for header in site_wide["headers"]}
        self.assertTrue({"X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options"} <= names)


class LimitsCopyTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_pages_state_the_configured_limits(self):
        image = self.client.get("/png-to-webp").get_data(as_text=True)
        self.assertIn(f"up to {limits.IMAGE_UPLOAD_MB} MB", image)
        self.assertIn(f'data-image-mb="{limits.IMAGE_UPLOAD_MB}"', image)
        batch = self.client.get("/batch-image-converter").get_data(as_text=True)
        self.assertIn(f"{limits.BATCH_UPLOAD_MB} MB per batch", batch)
        guide = self.client.get("/guides/video-file-size-estimates").get_data(as_text=True)
        self.assertIn(f'data-limit-mib="{limits.DOWNLOAD_MB}"', guide)
        self.assertIn(f"The {limits.DOWNLOAD_MB} MiB preparation limit", guide)

    def test_no_page_promises_the_old_limit_or_file_lifecycle(self):
        stale = re.compile(r"512 (MB|Mo|MiB)|about an hour|15 minutes|fresh signed link|Durable Object|une heure|una hora")
        for path in ("/", "/youtube-to-mp3", "/youtube-video-downloader", "/youtube-shorts-downloader", "/about",
                     "/privacy-policy", "/guides/temporary-download-links", "/guides/youtube-mp3-on-phone",
                     "/dailymotion-video-downloader", "/es", "/fr", "/es/youtube-to-mp3", "/fr/youtube-to-mp3"):
            response = self.client.get(path)
            if response.status_code == 404:
                continue
            with self.subTest(path=path):
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(stale.search(response.get_data(as_text=True)))

    def test_privacy_policy_names_the_current_host(self):
        html = self.client.get("/privacy-policy").get_data(as_text=True)
        self.assertNotIn("Cloudflare", html)
        self.assertIn("Vercel", html)


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        _tmp.cleanup()
