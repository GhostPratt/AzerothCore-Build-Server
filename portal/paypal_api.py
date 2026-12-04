"""
A minimal PayPal client for the donation page: one-time payments through
Orders v2. Game accounts are free; nothing here gates access to the game.

Standard library only (urllib + base64). The REST app's client id lives in
instances.json (`portal.paypal_client_id`), the client secret in secrets.json
(`portal.paypal_client_secret`). `portal.paypal_env` picks the sandbox or the
live API; apps are separate in each.

    orders  https://developer.paypal.com/docs/api/orders/v2/
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import common

HOSTS = {"sandbox": "https://api-m.sandbox.paypal.com", "live": "https://api-m.paypal.com"}
TIMEOUT = 20
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

class PayPalError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"paypal {status}: {message}")
        self.status = status
        self.message = message


def config() -> tuple[dict, dict]:
    raw = common.load_raw_config()
    sec = common.load_secrets()
    return common.portal_settings(raw), dict(sec.get("portal") or {})


def configured() -> bool:
    """Donations are open once the REST app's id and secret are set. Until then
    the portal runs without them and the donation page says so."""
    settings, secret = config()
    return bool(settings["paypal_client_id"] and secret.get("paypal_client_secret"))


def host(settings: dict | None = None) -> str:
    settings = settings or config()[0]
    return HOSTS.get(settings["paypal_env"], HOSTS["sandbox"])


def valid_id(value) -> bool:
    return isinstance(value, str) and bool(ID_RE.fullmatch(value))


# --------------------------------------------------------------------------
# REST
# --------------------------------------------------------------------------

_token_lock = threading.Lock()
_token: dict = {"value": "", "expires": 0.0, "key": ""}


def _http(method: str, url: str, headers: dict, body: bytes | None) -> dict:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = resp.read()
            return json.loads(data.decode()) if data.strip() else {}
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode())
            details = payload.get("details") or []
            message = (payload.get("message") or payload.get("error_description")
                       or payload.get("error") or exc.reason)
            if details:
                message = f"{message}: " + "; ".join(
                    f"{d.get('issue', '')} {d.get('description', '')}".strip() for d in details)
        except (ValueError, AttributeError):
            message = str(exc.reason)
        raise PayPalError(exc.code, str(message)[:300]) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise PayPalError(0, f"{type(exc).__name__}: {str(exc)[:200]}") from None


def access_token() -> str:
    """Client-credentials token, cached until shortly before it expires."""
    settings, secret = config()
    client_id = settings["paypal_client_id"]
    client_secret = secret.get("paypal_client_secret") or ""
    if not client_id or not client_secret:
        raise PayPalError(0, "paypal_client_id / paypal_client_secret are not set")
    key = f"{settings['paypal_env']}:{client_id}"
    with _token_lock:
        if _token["key"] == key and _token["expires"] > time.time() + 60:
            return _token["value"]
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        out = _http("POST", host(settings) + "/v1/oauth2/token",
                    {"Authorization": f"Basic {basic}",
                     "Content-Type": "application/x-www-form-urlencoded",
                     "Accept": "application/json"},
                    b"grant_type=client_credentials")
        _token.update(value=str(out.get("access_token") or ""), key=key,
                      expires=time.time() + float(out.get("expires_in") or 300))
        if not _token["value"]:
            raise PayPalError(0, "no access token in PayPal's reply")
        return _token["value"]


def request(method: str, path: str, payload: dict | None = None) -> dict:
    settings, _ = config()
    headers = {"Authorization": f"Bearer {access_token()}", "Accept": "application/json",
               "Content-Type": "application/json", "Prefer": "return=representation"}
    body = None
    if method == "POST":
        body = json.dumps(payload or {}).encode()
        headers["PayPal-Request-Id"] = str(uuid.uuid4())
    elif payload:
        path += "?" + urllib.parse.urlencode(payload)
    return _http(method, host(settings) + path, headers, body)


# --------------------------------------------------------------------------
# one-time payments (donations)
# --------------------------------------------------------------------------

TIP_MIN, TIP_MAX = 1.00, 500.00


def tip_amount(text) -> str | None:
    """'5', '5.5', '$5.50' -> '5.50'; None when not a sane amount."""
    if text is None:
        return None
    raw = str(text).strip().lstrip("$").replace(",", "")
    if not re.fullmatch(r"\d{1,3}(\.\d{1,2})?", raw):
        return None
    value = round(float(raw), 2)
    if value < TIP_MIN or value > TIP_MAX:
        return None
    return f"{value:.2f}"


def create_order(amount: str, tip_id: int, description: str) -> tuple[str, str]:
    """A one-time payment awaiting approval: (order id, approve url)."""
    settings, _ = config()
    base = settings["base_url"].rstrip("/")
    out = request("POST", "/v2/checkout/orders", {
        "intent": "CAPTURE",
        "purchase_units": [{
            "reference_id": f"tip-{int(tip_id)}",
            "custom_id": str(int(tip_id)),
            "description": description[:127],
            "amount": {"currency_code": "USD", "value": amount},
        }],
        "payment_source": {"paypal": {"experience_context": {
            "brand_name": (settings["business_name"] or "player portal")[:127],
            "locale": "en-US",
            "shipping_preference": "NO_SHIPPING",
            "user_action": "PAY_NOW",
            "return_url": f"{base}/tip/return",
            "cancel_url": f"{base}/tip/cancel",
        }}},
    })
    approve = next((l.get("href") for l in out.get("links") or []
                    if l.get("rel") in ("payer-action", "approve")), "")
    order_id = str(out.get("id") or "")
    if not valid_id(order_id) or not approve:
        raise PayPalError(0, "PayPal's reply had no order id or approve link")
    return order_id, approve


def capture_order(order_id: str) -> dict:
    """Take the money after approval. {"status", "amount", "capture_id", "payer_email"}."""
    if not valid_id(order_id):
        raise PayPalError(0, "bad order id")
    try:
        out = request("POST", f"/v2/checkout/orders/{order_id}/capture", {})
    except PayPalError as exc:
        if "ORDER_ALREADY_CAPTURED" not in exc.message:
            raise
        out = request("GET", f"/v2/checkout/orders/{order_id}")
    units = out.get("purchase_units") or [{}]
    captures = ((units[0].get("payments") or {}).get("captures") or [{}])
    cap = captures[0]
    return {
        "status": out.get("status"),
        "capture_status": cap.get("status"),
        "amount": (cap.get("amount") or {}).get("value"),
        "capture_id": cap.get("id"),
        "payer_email": (out.get("payer") or {}).get("email_address"),
    }
