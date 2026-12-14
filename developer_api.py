"""Paid YouTube Transcript API: Dodo subscriptions, API keys and metering.

Ported from the Cloudflare Worker (src/transcript-api.mjs). Each account is one
Redis record, `dev:<account id>`, holding hashes of the owner token and API
key, Dodo IDs, the billing period and usage. Updates take a short Redis lock,
as the per-account Durable Object used to serialize them. An unpaid (pending)
account expires after 45 days; an activated one is kept.

An API key looks like sfn_<account id>_<secret>; the browser keeps
<account id>.<owner token> in the sfn_developer cookie.
"""

import json
import logging
import os
import re
import secrets
from datetime import datetime
from urllib.parse import quote

from flask import Blueprint, Response, request

import db
import dodo
import edge
import store
from extractors import AnalysisError, DetectError
from transcripts import get_transcript

bp = Blueprint("developer_api", __name__)
COOKIE = "sfn_developer"
ACCOUNT = re.compile(r"^[a-f0-9]{32}$")
SUBSCRIPTION = re.compile(r"^sub_[A-Za-z0-9]+$")
SESSION = re.compile(r"^cks_[A-Za-z0-9]+$")
LIMIT = 1000
PENDING_TTL = 45 * 86400
RESERVATION_MS = 180_000
TRANSCRIPT_HEADERS = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}


def configured():
    return store.get_store().persistent and all(os.environ.get(name) for name in (
        "DODO_API_KEY", "DODO_TRANSCRIPT_PRODUCT_ID", "DODO_TRANSCRIPT_WEBHOOK_SECRET"))


def _key(account_id):
    return f"dev:{account_id}"


def _credentials():
    match = re.fullmatch(r"([a-f0-9]{32})\.([A-Za-z0-9_-]{43})", request.cookies.get(COOKIE, ""))
    return {"id": match[1], "token": match[2]} if match else None


def _api_key():
    match = re.fullmatch(r"Bearer (sfn_([a-f0-9]{32})_([A-Za-z0-9_-]{43}))", request.headers.get("Authorization", ""))
    return {"id": match[2], "key": match[1]} if match else None


def _set_cookie(response, account_id, token):
    response.set_cookie(COOKIE, f"{account_id}.{token}", max_age=34_560_000, path="/",
                        secure=True, httponly=True, samesite="Lax")
    return response


def _parse_time(value):
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


def call(account_id, action, body=None):
    """The Durable Object's operations. Returns (result dict, HTTP-like status)."""
    body = body or {}
    key = _key(account_id)
    if action == "create":
        state = {"ownerHash": body["ownerHash"], "keyHash": None, "status": "pending", "sessionIds": [],
                 "subscriptionId": None, "periodStart": 0, "periodEnd": 0, "used": 0, "pending": {},
                 "minute": 0, "calls": 0}
        if not store.set_json(key, state, PENDING_TTL, only_new=True):
            return {"error": "Account exists."}, 409
        return {"ok": True}, 200
    with store.lock(key):
        state = store.get_json(key)
        if not state:
            return {"error": "Account not found."}, 404
        now = dodo.now_ms()
        owner = bool(body.get("ownerHash")) and body.get("ownerHash") == state["ownerHash"]
        key_ok = bool(body.get("keyHash")) and body.get("keyHash") == state["keyHash"]

        def fresh_pending():
            return {name: at for name, at in state["pending"].items() if now - at < RESERVATION_MS}

        if action == "session":
            if not owner or not SESSION.fullmatch(str(body.get("sessionId") or "")) or len(state["sessionIds"]) >= 5:
                return {"error": "Checkout unavailable."}, 403
            state["sessionIds"].append(body["sessionId"])
        elif action == "status":
            if not owner:
                return {"error": "Invalid account."}, 403
            return {"status": state["status"], "active": state["status"] == "active" and state["periodEnd"] > now,
                    "used": state["used"], "limit": LIMIT, "remaining": max(0, LIMIT - state["used"]),
                    "periodEnd": state["periodEnd"] or None, "hasKey": bool(state["keyHash"])}, 200
        elif action == "subscription":
            if not owner or not state["subscriptionId"]:
                return {"error": "Subscription not found."}, 403
            return {"subscriptionId": state["subscriptionId"]}, 200
        elif action == "key":
            if not owner or state["status"] != "active" or state["periodEnd"] <= now:
                return {"error": "No active subscription."}, 403
            state["pending"] = fresh_pending()
            if state["pending"]:
                return {"error": "Wait for active requests to finish before rotating the key."}, 409
            state["keyHash"] = body["keyHash"]
        elif action == "sync":
            subscription_id = str(body.get("subscriptionId") or "")
            if not SUBSCRIPTION.fullmatch(subscription_id) or (
                    body.get("sessionId") not in state["sessionIds"] and state["subscriptionId"] != subscription_id):
                return {"error": "Subscription mismatch."}, 409
            if state["subscriptionId"] and state["subscriptionId"] != subscription_id:
                return {"error": "Subscription mismatch."}, 409
            state["subscriptionId"] = subscription_id
            period_start, period_end = body.get("periodStart"), body.get("periodEnd")
            if (body.get("status") == "active" and body.get("paymentConfirmed") is True and
                    isinstance(period_end, int) and period_end > now):
                if isinstance(period_start, int) and period_start > state["periodStart"]:
                    state.update(periodStart=period_start, used=0, pending={})
                state.update(status="active", periodEnd=period_end)
            elif body.get("status") in ("cancelled", "expired", "failed", "on_hold", "paused"):
                state.update(status=body["status"], pending={})
        elif action == "reserve":
            if not key_ok:
                return {"code": "invalid_api_key", "error": "Invalid API key."}, 401
            if state["status"] != "active" or state["periodEnd"] <= now:
                return {"code": "subscription_inactive", "error": "Subscription inactive or renewal pending."}, 403
            state["pending"] = fresh_pending()
            if state["used"] + len(state["pending"]) >= LIMIT:
                return {"code": "quota_exceeded", "error": "Monthly transcript allowance used."}, 429
            if len(state["pending"]) >= 2:
                return {"code": "too_many_concurrent_requests", "error": "Two transcript requests are already processing."}, 429
            minute = now // 60000
            if state["minute"] != minute:
                state.update(minute=minute, calls=0)
            if state["calls"] >= 4:
                return {"code": "rate_limit_exceeded", "error": "Try again in a minute."}, 429
            state["calls"] += 1
            state["pending"][body["reservation"]] = now
        elif action == "settle":
            if state["pending"].pop(body.get("reservation"), None) is not None and body.get("success"):
                state["used"] += 1
        else:
            return {"error": "Not found."}, 404
        # Pending accounts keep their expiry; any account that has subscribed is kept.
        store.set_json(key, state, PENDING_TTL if state["status"] == "pending" and not state["subscriptionId"] else None)
        return {"ok": True}, 200


def _safe_call(account_id, action, body=None):
    try:
        return call(account_id, action, body)
    except store.StoreError:
        logging.exception("Developer account store unavailable")
        return {"error": "Account storage is unavailable."}, 503


@bp.get("/api/developer/status")
def status():
    available = configured()
    buyer = _credentials()
    if not buyer:
        return edge.json_response({"available": available, "active": False, "status": "signed_out", "limit": LIMIT})
    result, code = _safe_call(buyer["id"], "status", {"ownerHash": dodo.token_hash(buyer["token"])})
    if code != 200:
        return edge.json_response({"available": available, "active": False, "status": "signed_out", "limit": LIMIT})
    return edge.json_response({"available": available, **result})


@bp.post("/api/developer/checkout")
def checkout():
    if not configured():
        return edge.json_response({"error": "Subscription checkout is not configured yet."}, 503)
    if not edge.same_origin(required=True):
        return edge.json_response({"error": "Invalid checkout request."}, 403)
    if not store.rate_limit("event", f"developer-checkout:{edge.client_ip()}", 30):
        return edge.json_response({"error": "Too many checkout attempts."}, 429)
    buyer = _credentials()
    if buyer:
        prior, code = _safe_call(buyer["id"], "status", {"ownerHash": dodo.token_hash(buyer["token"])})
        if code != 200 or prior.get("status") != "pending":
            buyer = None
    try:
        if not buyer:
            buyer = {"id": secrets.token_hex(16), "token": dodo.random_token()}
            call(buyer["id"], "create", {"ownerHash": dodo.token_hash(buyer["token"])})
        site = edge.origin()
        session = dodo.post("/checkouts", {
            "product_cart": [{"product_id": os.environ["DODO_TRANSCRIPT_PRODUCT_ID"], "quantity": 1}],
            "metadata": {"transcript_account_id": buyer["id"]},
            "return_url": f"{site}/developers?checkout=returned",
            "cancel_url": f"{site}/developers?checkout=cancelled",
        })
        if not dodo.dodo_url(session.get("checkout_url")) or not SESSION.fullmatch(str(session.get("session_id") or "")):
            raise dodo.DodoError("Unexpected checkout response")
        _, saved = call(buyer["id"], "session", {"ownerHash": dodo.token_hash(buyer["token"]), "sessionId": session["session_id"]})
        if saved != 200:
            raise dodo.DodoError("Checkout session could not be saved")
    except (dodo.DodoError, store.StoreError, KeyError):
        logging.exception("Developer checkout unavailable")
        return edge.json_response({"error": "Checkout could not start. Please try later."}, 502)
    return _set_cookie(edge.json_response({"checkoutUrl": session["checkout_url"]}), buyer["id"], buyer["token"])


@bp.post("/api/developer/recovery")
def recovery():
    if not edge.same_origin(required=True):
        return edge.json_response({"error": "Invalid request."}, 403)
    buyer = _credentials()
    if not buyer:
        return edge.json_response({"error": "No developer account in this browser."}, 403)
    _, code = _safe_call(buyer["id"], "status", {"ownerHash": dodo.token_hash(buyer["token"])})
    if code != 200:
        return edge.json_response({"error": "Account unavailable."}, 403)
    return edge.json_response({"recoveryCode": f"{buyer['id']}.{buyer['token']}"})


@bp.post("/api/developer/redeem")
def redeem():
    if not edge.same_origin(required=True):
        return edge.json_response({"error": "Invalid request."}, 403)
    if not store.rate_limit("event", f"developer-redeem:{edge.client_ip()}", 30):
        return edge.json_response({"error": "Too many attempts."}, 429)
    raw = request.get_data(cache=False)
    try:
        code = json.loads(raw).get("code") if len(raw) <= 200 else None
    except (ValueError, AttributeError):
        code = None
    match = re.fullmatch(r"([a-f0-9]{32})\.([A-Za-z0-9_-]{43})", code.strip()) if isinstance(code, str) else None
    if not match:
        return edge.json_response({"error": "Invalid recovery code."}, 400)
    _, status_code = _safe_call(match[1], "status", {"ownerHash": dodo.token_hash(match[2])})
    if status_code != 200:
        return edge.json_response({"error": "Account not found."}, 404)
    return _set_cookie(edge.json_response({"ok": True}), match[1], match[2])


@bp.post("/api/developer/key")
def rotate_key():
    if not edge.same_origin(required=True):
        return edge.json_response({"error": "Invalid request."}, 403)
    buyer = _credentials()
    if not buyer:
        return edge.json_response({"error": "Sign in with your recovery code."}, 403)
    api_key = f"sfn_{buyer['id']}_{dodo.random_token()}"
    result, code = _safe_call(buyer["id"], "key", {"ownerHash": dodo.token_hash(buyer["token"]), "keyHash": dodo.token_hash(api_key)})
    return edge.json_response({"apiKey": api_key}) if code == 200 else edge.json_response(result, code)


@bp.post("/api/developer/portal")
def portal():
    if not configured():
        return edge.json_response({"error": "Billing is unavailable."}, 503)
    if not edge.same_origin(required=True):
        return edge.json_response({"error": "Invalid request."}, 403)
    buyer = _credentials()
    if not buyer:
        return edge.json_response({"error": "Restore your account first."}, 403)
    owned, code = _safe_call(buyer["id"], "subscription", {"ownerHash": dodo.token_hash(buyer["token"])})
    if code != 200:
        return edge.json_response({"error": "Subscription not found."}, 403)
    try:
        subscription = dodo.get(f"/subscriptions/{owned['subscriptionId']}")
        customer = str((subscription.get("customer") or {}).get("customer_id") or "")
        if (subscription.get("subscription_id") != owned["subscriptionId"] or
                (subscription.get("metadata") or {}).get("transcript_account_id") != buyer["id"] or
                subscription.get("product_id") != os.environ.get("DODO_TRANSCRIPT_PRODUCT_ID") or
                not re.fullmatch(r"cus_[A-Za-z0-9]+", customer)):
            return edge.json_response({"error": "Subscription unavailable."}, 403)
        return_url = quote(f"{edge.origin()}/developers", safe="")
        link = dodo.post(f"/customers/{customer}/customer-portal/session?return_url={return_url}").get("link")
        if not dodo.dodo_url(link):
            raise dodo.DodoError("Unexpected portal URL")
    except dodo.DodoError:
        logging.exception("Developer portal unavailable")
        return edge.json_response({"error": "Billing portal is unavailable. Please try again later."}, 502)
    return edge.json_response({"portalUrl": link})


def _transcript_error(code, message, status, headers=None):
    return edge.json_response({"code": code, "error": message}, status, {**TRANSCRIPT_HEADERS, **(headers or {})})


def read_transcript_request():
    """Validate a JSON transcript request as the public API routes require."""
    if not re.match(r"^application/json(?:\s*;|$)", request.headers.get("Content-Type", ""), re.I):
        return None, _transcript_error("unsupported_media_type", "Send a JSON request body.", 415)
    if (request.content_length or 0) > 4096:
        return None, _transcript_error("request_too_large", "The request is too large.", 413)
    raw = request.get_data(cache=True)
    try:
        data = json.loads(raw) if len(raw) <= 4096 else None
    except ValueError:
        data = None
    language = data.get("language") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or not isinstance(data.get("url"), str) or not data["url"].strip()
            or len(data["url"]) > 2048 or (language is not None and (
                not isinstance(language, str) or not re.fullmatch(r"[A-Za-z0-9-]{2,20}", language)))):
        return None, _transcript_error("invalid_request", "Send a YouTube video URL and an optional caption language code.", 400)
    return data, None


def run_transcript(data):
    """Call the caption extractor; returns (body, status)."""
    try:
        return get_transcript(data.get("url"), data.get("language")), 200
    except DetectError as exc:
        return {"error": str(exc), "code": "invalid_url"}, 400
    except AnalysisError as exc:
        return {"error": str(exc), "code": exc.code}, 422


@bp.route("/api/v2/youtube/transcript", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
def paid_transcript():
    if request.method != "POST":
        return _transcript_error("method_not_allowed", "Use POST.", 405, {"Allow": "POST"})
    data, error = read_transcript_request()
    if error:
        return error
    client = _api_key()
    if not client:
        return _transcript_error("api_key_required", "Send Authorization: Bearer <API key>.", 401)
    if not store.rate_limit("analyze", f"paid-transcript:{edge.client_ip()}", 8):
        return _transcript_error("rate_limit_exceeded", "Too many requests. Try again in a minute.", 429, {"Retry-After": "60"})
    reservation = dodo.random_token()
    reserved, code = _safe_call(client["id"], "reserve", {"keyHash": dodo.token_hash(client["key"]), "reservation": reservation})
    if code == 404:
        return _transcript_error("invalid_api_key", "Invalid API key.", 401)
    if code != 200:
        return edge.json_response(reserved, code, {**TRANSCRIPT_HEADERS, **({"Retry-After": "60"} if code == 429 else {})})
    body, status_code = run_transcript(data)
    db.record_event("transcript_successful" if status_code == 200 else "transcript_failed", "youtube", "youtube-to-transcript")
    _, settled = _safe_call(client["id"], "settle", {"reservation": reservation, "success": status_code == 200})
    if settled != 200:
        return _transcript_error("metering_unavailable", "Usage could not be recorded. Please retry later.", 503)
    return edge.json_response(body, status_code, TRANSCRIPT_HEADERS)


@bp.post("/api/developer/webhook")
def webhook():
    if not configured():
        return Response("Unavailable", 503)
    raw = request.get_data(cache=False)
    if (request.content_length or 0) > 65536 or len(raw) > 65536:
        return Response("Too large", 413)
    if not dodo.verify_webhook(request.headers, os.environ.get("DODO_TRANSCRIPT_WEBHOOK_SECRET"), raw):
        return Response("Invalid signature", 400)
    try:
        event = json.loads(raw)
    except ValueError:
        return Response("Invalid payload", 400)
    relevant = ("payment.succeeded", "subscription.active", "subscription.renewed", "subscription.updated",
                "subscription.on_hold", "subscription.failed", "subscription.cancelled", "subscription.expired",
                "subscription.paused", "refund.succeeded", "dispute.lost")
    kind = event.get("type") if isinstance(event, dict) else None
    if kind not in relevant:
        return Response("Ignored", 200)
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    try:
        payment = None
        if kind in ("payment.succeeded", "refund.succeeded", "dispute.lost"):
            payment_id = str(data.get("payment_id") or "")
            if not re.fullmatch(r"pay_[A-Za-z0-9]+", payment_id):
                return Response("Ignored", 200)
            payment = dodo.get(f"/payments/{payment_id}")
            if payment.get("payment_id") != payment_id or not SUBSCRIPTION.fullmatch(str(payment.get("subscription_id") or "")):
                return Response("Ignored", 200)
        subscription_id = str((payment or {}).get("subscription_id") or data.get("subscription_id") or "")
        if not SUBSCRIPTION.fullmatch(subscription_id):
            return Response("Ignored", 200)
        subscription = dodo.get(f"/subscriptions/{subscription_id}")
        account_id = str((subscription.get("metadata") or {}).get("transcript_account_id") or
                         ((payment or {}).get("metadata") or {}).get("transcript_account_id") or "")
        if (subscription.get("subscription_id") != subscription_id or not ACCOUNT.fullmatch(account_id) or
                subscription.get("product_id") != os.environ.get("DODO_TRANSCRIPT_PRODUCT_ID") or
                subscription.get("quantity") != 1):
            return Response("Ignored", 200)
        # Dodo's product_cart is for one-time items and can be null on subscription payments.
        # The fetched subscription above is the source of truth for product and quantity.
        if payment and payment.get("subscription_id") != subscription_id:
            return Response("Ignored", 200)
        state = "cancelled" if kind in ("refund.succeeded", "dispute.lost") else subscription.get("status")
        confirmed = ((kind == "payment.succeeded" and payment.get("status") == "succeeded" and
                      (payment.get("total_amount") or 0) > 0 and not payment.get("is_update_payment_method"))
                     or kind == "subscription.renewed")
        _, code = call(account_id, "sync", {
            "subscriptionId": subscription_id, "sessionId": (payment or {}).get("checkout_session_id") or "",
            "status": state, "paymentConfirmed": confirmed,
            "periodStart": _parse_time(subscription.get("previous_billing_date")),
            "periodEnd": _parse_time(subscription.get("next_billing_date")),
        })
        if code == 409:
            return Response("Ignored", 200)
        if code != 200:
            raise store.StoreError(f"Account sync failed: {code}")
    except (dodo.DodoError, store.StoreError):
        logging.exception("Transcript subscription sync failed")
        return Response("Try again", 503)
    return Response("OK", 200)
