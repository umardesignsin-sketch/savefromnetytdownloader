"""Batch Pro: a one-time Dodo purchase that allows larger image batches.

Ported from the Cloudflare Worker (src/batch-pass.mjs). Each order is one Redis
record, `bp:<order id>`, holding the hash of the browser's secret token, its
checkout sessions and payment state; it expires 45 days after creation. The
browser keeps `<order id>.<token>` in the sfn_batch_pass cookie.
"""

import json
import logging
import os
import re
import secrets

from flask import Blueprint, request

import dodo
import edge
import store

bp = Blueprint("batch_pass", __name__)
COOKIE = "sfn_batch_pass"
ORDER_ID = re.compile(r"^[a-f0-9]{32}$")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
PASS_DAYS = 30
RECORD_TTL = 45 * 86400
FREE_FILES, PAID_FILES = 5, 10


def configured():
    return (os.environ.get("BATCH_PASS_ENABLED") == "true" and store.get_store().persistent and
            all(os.environ.get(name) for name in ("DODO_API_KEY", "DODO_BATCH_PRODUCT_ID", "DODO_WEBHOOK_SECRET")))


def _key(order_id):
    return f"bp:{order_id}"


def _cookie_value():
    match = re.fullmatch(r"([a-f0-9]{32})\.([A-Za-z0-9_-]{43})", request.cookies.get(COOKIE, ""))
    return {"order_id": match[1], "token": match[2]} if match else None


def _set_cookie(response, order_id, token):
    response.set_cookie(COOKIE, f"{order_id}.{token}", max_age=(PASS_DAYS + 2) * 86400, path="/",
                        secure=True, httponly=True, samesite="Lax")
    return response


# --- Record operations (the Durable Object's endpoints) ---

def create_order(order_id, token):
    record = {"tokenHash": dodo.token_hash(token), "created": dodo.now_ms(), "status": "pending", "sessionIds": []}
    if not store.set_json(_key(order_id), record, RECORD_TTL, only_new=True):
        raise store.StoreError("Order already exists")


def order_status(order_id, token):
    """Status for the holder of token, or None when the order/token is unknown."""
    order = store.get_json(_key(order_id))
    if not order or dodo.token_hash(str(token or "")) != order.get("tokenHash"):
        return None
    active = order["status"] == "paid" and order.get("expiresAt", 0) > dodo.now_ms()
    return {"active": active, "pending": order["status"] == "pending", "expiresAt": order["expiresAt"] if active else None}


def _update(order_id, change):
    with store.lock(_key(order_id)):
        order = store.get_json(_key(order_id))
        if not order:
            return "missing"
        result = change(order)
        if result == "ok":
            store.set_json(_key(order_id), order, RECORD_TTL)
        return result


def add_session(order_id, session_id):
    def change(order):
        if order["status"] != "pending" or len(order["sessionIds"]) >= 5:
            return "exhausted"
        order["sessionIds"].append(session_id)
        return "ok"
    return _update(order_id, change)


def mark_paid(order_id, payment_id, session_id):
    def change(order):
        if not order["sessionIds"]:
            return "not_ready"
        if not session_id or session_id not in order["sessionIds"]:
            return "wrong_session"
        if order["status"] in ("revoked", "paid"):
            return "unchanged"
        order.update(status="paid", paymentId=payment_id, expiresAt=dodo.now_ms() + PASS_DAYS * 86400 * 1000)
        return "ok"
    return _update(order_id, change)


def revoke(order_id, payment_id):
    def change(order):
        if order.get("paymentId") != payment_id:
            return "mismatch"
        order["status"] = "revoked"
        return "ok"
    return _update(order_id, change)


# --- Helpers used by the image batch route ---

def active_order():
    """The paid order ID for this browser, or None."""
    if not configured():
        return None
    buyer = _cookie_value()
    if not buyer:
        return None
    try:
        result = order_status(buyer["order_id"], buyer["token"])
    except store.StoreError:
        return None
    return buyer["order_id"] if result and result["active"] else None


# --- Routes ---

@bp.get("/api/batch-pass/status")
def status():
    available = configured()
    buyer = _cookie_value() if available else None
    base = {"available": available, "active": False, "pending": False, "freeFiles": FREE_FILES, "paidFiles": PAID_FILES}
    if not buyer:
        return edge.json_response(base)
    try:
        result = order_status(buyer["order_id"], buyer["token"])
    except store.StoreError:
        result = None
    return edge.json_response({**base, **result} if result else base)


@bp.post("/api/batch-pass/recovery")
def recovery():
    if not configured():
        return edge.json_response({"error": "Batch Pro is unavailable."}, 503)
    if not edge.same_origin(required=True):
        return edge.json_response({"error": "Invalid request."}, 403)
    buyer = _cookie_value()
    if not buyer or not active_order():
        return edge.json_response({"error": "No active Batch Pro pass in this browser."}, 403)
    return edge.json_response({"recoveryCode": f"{buyer['order_id']}.{buyer['token']}"})


@bp.post("/api/batch-pass/redeem")
def redeem():
    if not configured():
        return edge.json_response({"error": "Batch Pro is unavailable."}, 503)
    if not edge.same_origin(required=True):
        return edge.json_response({"error": "Invalid request."}, 403)
    if not store.rate_limit("event", f"batch-redeem:{edge.client_ip()}", 30):
        return edge.json_response({"error": "Too many attempts. Try again shortly."}, 429)
    raw = request.get_data(cache=False)
    if (request.content_length or 0) > 200 or len(raw) > 200:
        return edge.json_response({"error": "Invalid recovery code."}, 400)
    try:
        code = json.loads(raw).get("code")
    except (ValueError, AttributeError):
        return edge.json_response({"error": "Invalid recovery code."}, 400)
    match = re.fullmatch(r"([a-f0-9]{32})\.([A-Za-z0-9_-]{43})", code.strip()) if isinstance(code, str) else None
    if not match:
        return edge.json_response({"error": "Invalid recovery code."}, 400)
    try:
        result = order_status(match[1], match[2])
    except store.StoreError:
        result = None
    if result is None:
        return edge.json_response({"error": "This pass was not found."}, 404)
    if not result["active"]:
        return edge.json_response({"error": "This pass is unavailable or expired."}, 403)
    return _set_cookie(edge.json_response({"active": True}), match[1], match[2])


@bp.post("/api/batch-pass/checkout")
def checkout():
    if not configured():
        return edge.json_response({"error": "Checkout is not available yet."}, 503)
    if not edge.same_origin(required=True):
        return edge.json_response({"error": "Invalid checkout request."}, 403)
    if active_order():
        return edge.json_response({"error": "Your batch pass is already active."}, 409)
    if not store.rate_limit("download", f"batch-checkout:{edge.client_ip()}", 2):
        return edge.json_response({"error": "Too many checkout attempts. Try again shortly."}, 429)
    buyer = _cookie_value()
    if buyer:
        try:
            previous = order_status(buyer["order_id"], buyer["token"])
        except store.StoreError:
            previous = None
        if not previous or not previous["pending"]:
            buyer = None
    try:
        if not buyer:
            buyer = {"order_id": secrets.token_hex(16), "token": dodo.random_token()}
            create_order(buyer["order_id"], buyer["token"])
        site = edge.origin()
        checkout_session = dodo.post("/checkouts", {
            "product_cart": [{"product_id": os.environ["DODO_BATCH_PRODUCT_ID"], "quantity": 1}],
            "metadata": {"batch_order_id": buyer["order_id"]},
            "return_url": f"{site}/batch-image-converter?checkout=returned",
            "cancel_url": f"{site}/batch-image-converter?checkout=cancelled",
        })
        if not dodo.dodo_url(checkout_session.get("checkout_url")):
            raise dodo.DodoError("Unexpected checkout URL")
        if not re.fullmatch(r"cks_[A-Za-z0-9]+", str(checkout_session.get("session_id") or "")):
            raise dodo.DodoError("Unexpected checkout session")
        if add_session(buyer["order_id"], checkout_session["session_id"]) != "ok":
            raise dodo.DodoError("Checkout attempts exhausted")
    except (dodo.DodoError, store.StoreError, KeyError):
        logging.exception("Batch checkout unavailable")
        return edge.json_response({"error": "Checkout could not start. Please try again later."}, 502)
    response = edge.json_response({"checkoutUrl": checkout_session["checkout_url"]})
    return _set_cookie(response, buyer["order_id"], buyer["token"])


@bp.post("/api/batch-pass/webhook")
def webhook():
    if not configured():
        return "Unavailable", 503
    raw = request.get_data(cache=False)
    if (request.content_length or 0) > 65536 or len(raw) > 65536:
        return "Too large", 413
    if not dodo.verify_webhook(request.headers, os.environ.get("DODO_WEBHOOK_SECRET"), raw):
        return "Invalid signature", 400
    try:
        event = json.loads(raw)
    except ValueError:
        return "Invalid payload", 400
    kind = event.get("type") if isinstance(event, dict) else None
    data = (event.get("data") or {}) if isinstance(event, dict) else {}
    payment_id = data.get("payment_id") if isinstance(data, dict) else None
    if kind not in ("payment.succeeded", "refund.succeeded", "dispute.lost"):
        return "OK", 200
    if not re.fullmatch(r"pay_[A-Za-z0-9]+", str(payment_id or "")):
        return "Ignored", 200
    try:
        payment = dodo.get(f"/payments/{payment_id}")
        order_id = str((payment.get("metadata") or {}).get("batch_order_id") or "")
        if kind == "payment.succeeded":
            cart = payment.get("product_cart") or []
            if (payment.get("status") != "succeeded" or payment.get("payment_id") != payment_id or
                    not ORDER_ID.fullmatch(order_id) or
                    not re.fullmatch(r"cks_[A-Za-z0-9]+", str(payment.get("checkout_session_id") or "")) or
                    len(cart) != 1 or cart[0].get("product_id") != os.environ.get("DODO_BATCH_PRODUCT_ID") or
                    cart[0].get("quantity") != 1):
                return "Ignored", 200
            result = mark_paid(order_id, payment_id, payment["checkout_session_id"])
        elif ORDER_ID.fullmatch(order_id):
            result = revoke(order_id, payment_id)
        else:
            result = "ok"
        # As in the Worker, anything but success asks Dodo to retry later.
        if result not in ("ok", "unchanged"):
            raise store.StoreError(result)
    except (dodo.DodoError, store.StoreError):
        logging.exception("Batch pass webhook failed")
        return "Try again", 503
    return "OK", 200
