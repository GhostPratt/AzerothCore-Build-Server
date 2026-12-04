"""
The portal's HTTP handler: the proxy gate, the pages, and the donation
endpoints.

Only the reverse proxy may talk to it (portal.trusted_proxies), and only over
https as seen by that proxy (X-Forwarded-Proto). /healthz is the one route
open to any peer, because acbuild polls it over the LAN. Handlers validate,
read, and enqueue; the worker thread does everything that touches a
worldserver.
"""

from __future__ import annotations

import hmac
import json
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import common
from portal import armory, auth, blp, charmodel, db, game, mailer, pages, paypal_api, srp6, store, totp

STATIC_DIR = Path(__file__).resolve().parent / "static"
ICON_CACHE = Path(__file__).resolve().parent / "cache" / "icons"
ICON_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\.png$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
FORM_MAX = 64 * 1024
MAX_GAME_ACCOUNTS = 5              # per portal account; accounts are free, so cap them
STARTED = time.time()

CSP = ("default-src 'self'; style-src 'self' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; img-src 'self' data:; "
       "form-action 'self' https://www.paypal.com https://www.sandbox.paypal.com; "
       "frame-ancestors 'none'")
# the armory runs the self-hosted three.js viewer and shows race/class
# portraits from Wowhead's icon CDN (item icons come from the client)
ARMORY_CSP = ("default-src 'self'; style-src 'self' https://fonts.googleapis.com; "
              "font-src https://fonts.gstatic.com; img-src 'self' data: blob: https://wow.zamimg.com; "
              "script-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'")


def log(message: str) -> None:
    print(f"[web] {message}", file=sys.stderr, flush=True)


def settings() -> dict:
    return common.portal_settings(common.load_raw_config())


class Redirect(Exception):
    def __init__(self, location: str, cookie: str | None = None):
        self.location = location
        self.cookie = cookie


class Page(Exception):
    """Render this HTML with this status and stop."""
    def __init__(self, html: str, status: int = 200, cookie: str | None = None):
        self.html = html
        self.status = status
        self.cookie = cookie


class PortalHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "acbuild-portal"
    sys_version = ""

    # -- plumbing ---------------------------------------------------------
    def log_message(self, fmt, *args):  # noqa: N802 - keep the journal quiet
        pass

    csp = CSP

    def send_bytes(self, body: bytes, ctype: str, status: int = 200, extra=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", self.csp)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_html(self, html: str, status: int = 200, cookie: str | None = None) -> None:
        extra = {"Set-Cookie": cookie} if cookie else None
        self.send_bytes(html.encode(), "text/html; charset=utf-8", status, extra)

    def send_json(self, data, status: int = 200) -> None:
        self.send_bytes(json.dumps(data).encode(), "application/json", status)

    def send_text(self, text: str, status: int) -> None:
        self.send_bytes((text + "\n").encode(), "text/plain; charset=utf-8", status)

    def redirect(self, location: str, cookie: str | None = None) -> None:
        extra = {"Location": location}
        if cookie:
            extra["Set-Cookie"] = cookie
        self.send_bytes(b"", "text/plain", 303, extra)

    def read_body(self, limit: int) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > limit:
            raise Page(pages.message_page("Request too large", "The request body is too large."),
                       413)
        return self.rfile.read(length) if length else b""

    def read_form(self) -> dict:
        body = self.read_body(FORM_MAX)
        parsed = urllib.parse.parse_qs(body.decode(errors="replace"), keep_blank_values=True)
        return {k: v[0] for k, v in parsed.items()}

    def client_ip(self) -> str:
        fwd = self.headers.get("X-Forwarded-For") or ""
        if fwd:
            return fwd.split(",")[-1].strip()[:45]
        return self.client_address[0]

    # -- routing ------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        self.handle_any("GET")

    def do_HEAD(self):  # noqa: N802
        self.handle_any("GET")

    def do_POST(self):  # noqa: N802
        self.handle_any("POST")

    def handle_any(self, method: str) -> None:
        url = urllib.parse.urlparse(self.path)
        path = url.path
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            if path == "/healthz" and method == "GET":
                self.api_health()
                return
            cfg = settings()
            if self.client_address[0] not in cfg["trusted_proxies"]:
                # name the peer, so the owner knows what to put in trusted_proxies
                log(f"refused {method} {path} from {self.client_address[0]}: not in "
                    f"portal.trusted_proxies {cfg['trusted_proxies']}")
                self.send_text("portal is served through its proxy only", 403)
                return
            if (self.headers.get("X-Forwarded-Proto") or "").lower() != "https":
                self.send_text("https required", 400)
                return
            if path.startswith("/static/"):
                self.serve_static(path[len("/static/"):])
                return
            if path.startswith("/icons/") and method == "GET":
                self.serve_icon(path[len("/icons/"):])
                return
            self.route(method, path, query, cfg)
        except Redirect as r:
            self.redirect(r.location, r.cookie)
        except Page as p:
            self.send_html(p.html, p.status, p.cookie)
        except BrokenPipeError:
            pass
        except db.Error as exc:
            log(f"{method} {path}: database: {exc}")
            self.send_html(pages.message_page(
                "Temporarily unavailable",
                "The portal's database is not reachable right now. Try again in a minute."), 503)
        except Exception as exc:  # noqa: BLE001
            masks = common.mask_values(common.load_secrets(), common.load_raw_config())
            log(f"{method} {path}: {type(exc).__name__}: "
                + common.redact(str(exc)[:200], masks) + "\n"
                + common.redact(traceback.format_exc()[-1200:], masks))
            try:
                self.send_html(pages.message_page(
                    "Something went wrong", "The portal hit an error. Try again in a minute."),
                    500)
            except (BrokenPipeError, OSError):
                pass

    def serve_static(self, rel: str) -> None:
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR.resolve() not in target.parents or not target.is_file():
            self.send_text("not found", 404)
            return
        ctype = {".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml",
                 ".ico": "image/x-icon"}.get(target.suffix.lower(), "application/octet-stream")
        self.send_bytes(target.read_bytes(), ctype)

    def serve_icon(self, name: str) -> None:
        """An item icon from the configured client, converted once and cached."""
        if not ICON_RE.fullmatch(name) or ".." in name:
            self.send_text("not found", 404)
            return
        target = ICON_CACHE / name.lower()
        if not target.is_file():
            stem = name[:-4]
            try:
                data = charmodel.client().read(f"Interface\\Icons\\{stem}.blp")
                png = blp.to_png(data, 56)
            except (FileNotFoundError, charmodel.ModelError, blp.BLPError):
                self.redirect(f"https://wow.zamimg.com/images/wow/icons/medium/{stem.lower()}.jpg")
                return
            ICON_CACHE.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_bytes(png)
            tmp.replace(target)
        self.send_bytes(target.read_bytes(), "image/png", extra={"Cache-Control": "public, max-age=2592000"})

    def serve_model(self, r: dict, name: str) -> None:
        """The character's GLB, built from the client on first request."""
        c = armory.character(r, name)
        if not c:
            self.send_text("not found", 404)
            return
        v = c["viewer"]
        look = {k: v[k] for k in ("skin", "face", "hairStyle", "hairColor", "facialStyle")}
        try:
            data = charmodel.build(v["race"], v["gender"], look, c["model_items"])
        except (charmodel.ModelError, FileNotFoundError) as exc:
            log(f"model {name}: {exc}")
            self.send_text("model unavailable", 503)
            return
        except Exception as exc:  # noqa: BLE001 - a bad asset must not 500 the page
            log(f"model {name}: {type(exc).__name__}: {exc}")
            self.send_text("model unavailable", 503)
            return
        self.send_bytes(data, "model/gltf-binary", extra={"Cache-Control": "public, max-age=300"})

    def route(self, method: str, path: str, query: dict, cfg: dict) -> None:
        session = auth.load_session(self.headers.get("Cookie"))
        form = self.read_form() if method == "POST" else {}
        if method == "POST":
            self.check_csrf(session, form)

        m = re.fullmatch(r"/armory(?:/([\w.-]+)(?:/([^/]+))?)?", path)
        if m and method == "GET":
            self.csp = ARMORY_CSP
            self.route_armory(m.group(1), m.group(2), session, query)
            return
        m = re.fullmatch(r"/game/(\d+)/(password|2fa)", path)
        if m:
            self.route_game(method, int(m.group(1)), m.group(2), session, form, cfg)
            return

        table = {
            ("GET", "/"): lambda: self.send_html(pages.home_page(session, query.get("msg"))),
            ("GET", "/login"): lambda: self.page_root(session, query),
            ("GET", "/signup"): lambda: self.page_signup(session),
            ("POST", "/signup"): lambda: self.post_signup(form, cfg),
            ("GET", "/verify"): lambda: self.get_verify(query, cfg),
            ("POST", "/login"): lambda: self.post_login(form, cfg),
            ("POST", "/logout"): lambda: self.post_logout(session),
            ("GET", "/about"): lambda: self.send_html(pages.text_page("About", "about", session)),
            ("GET", "/donate"): lambda: self.page_tip(session, query),
            ("GET", "/tip"): lambda: self.page_tip(session, query),
            ("POST", "/tip"): lambda: self.post_tip(session, form, cfg),
            ("GET", "/tip/return"): lambda: self.tip_return(session, query),
            ("GET", "/tip/cancel"): lambda: self.tip_cancel(session, query),
            ("GET", "/download"): lambda: self.send_html(pages.text_page("The game client", "download", session)),
            ("GET", "/contact"): lambda: self.page_contact(session, query),
            ("POST", "/contact"): lambda: self.post_contact(session, form, cfg),
            ("GET", "/forgot"): lambda: self.page_forgot(),
            ("POST", "/forgot"): lambda: self.post_forgot(form, cfg),
            ("GET", "/reset"): lambda: self.page_reset(query),
            ("POST", "/reset"): lambda: self.post_reset(form),
            ("GET", "/account"): lambda: self.page_account(session, query),
            ("POST", "/account/resend"): lambda: self.post_resend(session, cfg),
            ("POST", "/account/armory"): lambda: self.post_armory_optout(session, form),
            ("GET", "/account/password"): lambda: self.page_portal_password(session),
            ("POST", "/account/password"): lambda: self.post_portal_password(session, form),
            ("GET", "/game/new"): lambda: self.page_game_new(session),
            ("POST", "/game/new"): lambda: self.post_game_new(session, form, cfg),
            ("GET", "/game/claim"): lambda: self.page_game_claim(session),
            ("POST", "/game/claim"): lambda: self.post_game_claim(session, form),
        }
        handler = table.get((method, path))
        if not handler:
            self.send_html(pages.message_page("Not found", "There is no such page."), 404)
            return
        handler()

    # -- guards ---------------------------------------------------------------
    def check_csrf(self, session: dict | None, form: dict) -> None:
        token = form.get("csrf") or ""
        if session:
            ok = hmac.compare_digest(token, session["csrf_token"])
        else:
            ok = auth.check_stateless_csrf(token)
        if not ok:
            raise Page(pages.message_page("Form expired", "The form expired, reload and try again."),
                       403)

    def require_session(self, session: dict | None) -> dict:
        if not session:
            raise Redirect("/login")
        return session

    def require_verified(self, session: dict | None) -> dict:
        session = self.require_session(session)
        if not session.get("email_verified_at"):
            raise Redirect("/account")
        return session

    def require_open(self) -> None:
        if not store.enforcement_enabled():
            raise Redirect("/account?msg=not_open")

    def limited(self, name: str, key) -> None:
        if not auth.allow(name, key):
            raise Page(pages.message_page("Too many attempts", "Too many attempts, wait a while."),
                       429)

    def owned_game_account(self, session: dict, game_account_id: int) -> dict:
        row = store.game_account(game_account_id)
        if not row or row.get("portal_account_id") != session["portal_account_id"]:
            raise Page(pages.message_page("Not found", "There is no such game account.", session),
                       404)
        return row

    # -- anonymous pages -------------------------------------------------------
    def page_root(self, session, query) -> None:
        if session:
            raise Redirect("/account")
        self.send_html(pages.signin_page(auth.stateless_csrf(), flash=query.get("msg")))

    def page_signup(self, session) -> None:
        if session:
            raise Redirect("/account")
        self.send_html(pages.signup_page(auth.stateless_csrf()))

    def post_signup(self, form: dict, cfg: dict) -> None:
        email = (form.get("email") or "").strip().lower()
        pw, pw2 = form.get("password") or "", form.get("password2") or ""
        csrf = auth.stateless_csrf()
        if len(email) > store.EMAIL_MAX or not EMAIL_RE.fullmatch(email):
            raise Page(pages.signup_page(csrf, email, "that does not look like an email address"))
        err = auth.validate_portal_password(pw)
        if err:
            raise Page(pages.signup_page(csrf, email, err))
        if pw != pw2:
            raise Page(pages.signup_page(csrf, email, "the two passwords differ"))
        self.limited("signup_ip", self.client_ip())
        if store.portal_account_by_email(email):
            # same answer as a new sign-up: the page must not reveal who has an account
            self.send_html(pages.signup_done_page())
            return
        account_id = store.create_portal_account(email, auth.hash_password(pw))
        mail_failed = not self.send_verify_mail(account_id, email, cfg)
        self.send_html(pages.signup_done_page(mail_failed))

    def send_verify_mail(self, account_id: int, email: str, cfg: dict) -> bool:
        raw = auth.issue_token(account_id, "verify")
        link = f"{cfg['base_url'].rstrip('/')}/verify?token={raw}"
        try:
            mailer.send(email, *mailer.verify_email(link))
            return True
        except mailer.MailError as exc:
            log(f"verify mail failed: {exc}")
            return False

    def get_verify(self, query: dict, cfg: dict) -> None:
        self.limited("token_ip", self.client_ip())
        account_id = auth.consume_token(query.get("token") or "", "verify")
        if not account_id:
            raise Redirect("/login?msg=verify_failed")
        store.mark_verified(account_id)
        raw, _ = auth.new_session(account_id, self.client_ip(), cfg["session_days"])
        raise Redirect("/account?msg=verified", auth.cookie_header(raw, cfg["session_days"]))

    def post_login(self, form: dict, cfg: dict) -> None:
        email = (form.get("email") or "").strip().lower()[:store.EMAIL_MAX]
        pw = form.get("password") or ""
        self.limited("login_ip", self.client_ip())
        self.limited("login_email", email)
        account = store.portal_account_by_email(email) if EMAIL_RE.fullmatch(email) else None
        # verify against a dummy hash when the address is unknown, so the timing
        # does not say whether it exists
        stored = account["password_hash"] if account else auth.DUMMY_HASH
        if not auth.verify_password(pw, stored) or not account:
            raise Page(pages.signin_page(auth.stateless_csrf(),
                                         "wrong email address or password", email=email))
        raw, _ = auth.new_session(account["id"], self.client_ip(), cfg["session_days"])
        raise Redirect("/account", auth.cookie_header(raw, cfg["session_days"]))

    def post_logout(self, session) -> None:
        if session:
            auth.end_session(session["raw_token"])
        raise Redirect("/?msg=logged_out", auth.clear_cookie_header())

    def contact_csrf(self, session) -> str:
        return session["csrf_token"] if session else auth.stateless_csrf()

    def page_contact(self, session, query) -> None:
        self.send_html(pages.contact_page(self.contact_csrf(session), session=session,
                                          flash=query.get("msg")))

    def post_contact(self, session, form: dict, cfg: dict) -> None:
        values = {k: (form.get(k) or "").strip() for k in ("name", "email", "message")}
        csrf = self.contact_csrf(session)
        if not values["name"] or len(values["name"]) > 100:
            raise Page(pages.contact_page(csrf, values, "please give a name", session))
        if len(values["email"]) > store.EMAIL_MAX or not EMAIL_RE.fullmatch(values["email"]):
            raise Page(pages.contact_page(csrf, values, "that does not look like an email address",
                                          session))
        if not values["message"] or len(values["message"]) > 4000:
            raise Page(pages.contact_page(csrf, values, "the message is empty or over 4000 "
                                                        "characters", session))
        self.limited("contact_ip", self.client_ip())
        to = cfg["contact_email"] or cfg["support_email"]
        if not to:
            log("contact form: no contact_email configured")
            raise Redirect("/contact?msg=contact_failed")
        who = f"portal account {session['email']}" if session else "a visitor"
        body = (f"Contact form message from {who}.\n\nName: {values['name']}\n"
                f"Reply to: {values['email']}\nClient IP: {self.client_ip()}\n\n"
                f"{values['message']}\n")
        try:
            mailer.send(to, f"[portal contact] {values['name'][:60]}", body,
                        reply_to=values["email"])
        except mailer.MailError as exc:
            log(f"contact mail failed: {exc}")
            raise Redirect("/contact?msg=contact_failed")
        raise Redirect("/contact?msg=contact_sent")

    # -- donations (the routes and the table keep their first name, tip) -------
    def page_tip(self, session, query) -> None:
        self.send_html(pages.tip_page(self.contact_csrf(session), session, flash=query.get("msg")))

    def post_tip(self, session, form: dict, cfg: dict) -> None:
        csrf = self.contact_csrf(session)
        chosen = form.get("amount") or ""
        custom = (form.get("custom") or "").strip()
        message = (form.get("message") or "").strip()[:200]
        amount = paypal_api.tip_amount(custom if chosen == "custom" else chosen)
        if not amount:
            raise Page(pages.tip_page(csrf, session, "enter an amount between $1 and $500",
                                      amount=custom, message=message))
        if not paypal_api.configured():
            raise Page(pages.tip_page(csrf, session, "donations are not open yet", amount=custom,
                                      message=message))
        self.limited("tip_ip", self.client_ip())
        tip_id = store.insert_tip(amount, session["portal_account_id"] if session else None,
                                  message or None)
        try:
            order_id, approve = paypal_api.create_order(
                amount, tip_id, f"Donation to {cfg['business_name'] or 'the realms'}")
        except paypal_api.PayPalError as exc:
            log(f"tip {tip_id}: create order: {exc}")
            store.finish_tip(tip_id, "failed")
            raise Redirect("/tip?msg=tip_failed")
        store.set_tip_order(tip_id, order_id)
        raise Redirect(approve)

    def tip_return(self, session, query) -> None:
        order_id = query.get("token") or ""
        tip = store.tip_by_order(order_id) if paypal_api.valid_id(order_id) else None
        if not tip:
            raise Redirect("/tip?msg=tip_failed")
        if tip["status"] == "captured":
            raise Redirect("/tip?msg=tip_thanks")
        try:
            result = paypal_api.capture_order(order_id)
        except paypal_api.PayPalError as exc:
            log(f"tip {tip['id']}: capture: {exc}")
            store.finish_tip(int(tip["id"]), "failed")
            raise Redirect("/tip?msg=tip_failed")
        if result.get("status") == "COMPLETED" and result.get("capture_status") in ("COMPLETED", "PENDING"):
            store.finish_tip(int(tip["id"]), "captured", result.get("capture_id"),
                             result.get("payer_email"), result.get("amount"))
            log(f"tip {tip['id']}: captured {result.get('amount')} USD")
            raise Redirect("/tip?msg=tip_thanks")
        store.finish_tip(int(tip["id"]), "failed", result.get("capture_id"), result.get("payer_email"))
        raise Redirect("/tip?msg=tip_failed")

    def tip_cancel(self, session, query) -> None:
        order_id = query.get("token") or ""
        tip = store.tip_by_order(order_id) if paypal_api.valid_id(order_id) else None
        if tip and tip["status"] == "created":
            store.finish_tip(int(tip["id"]), "cancelled")
        raise Redirect("/tip?msg=tip_cancelled")

    def page_forgot(self) -> None:
        self.send_html(pages.forgot_page(auth.stateless_csrf()))

    def post_forgot(self, form: dict, cfg: dict) -> None:
        email = (form.get("email") or "").strip().lower()[:store.EMAIL_MAX]
        self.limited("forgot_ip", self.client_ip())
        self.limited("forgot_email", email)
        account = store.portal_account_by_email(email) if EMAIL_RE.fullmatch(email) else None
        if account:
            raw = auth.issue_token(account["id"], "reset")
            link = f"{cfg['base_url'].rstrip('/')}/reset?token={raw}"
            try:
                mailer.send(account["email"], *mailer.reset_email(link))
            except mailer.MailError as exc:
                log(f"reset mail failed: {exc}")
        self.send_html(pages.forgot_page(auth.stateless_csrf(), done=True))

    def page_reset(self, query: dict) -> None:
        token = query.get("token") or ""
        if not token:
            raise Redirect("/forgot")
        self.send_html(pages.reset_page(auth.stateless_csrf(), token))

    def post_reset(self, form: dict) -> None:
        token = form.get("token") or ""
        pw, pw2 = form.get("password") or "", form.get("password2") or ""
        csrf = auth.stateless_csrf()
        err = auth.validate_portal_password(pw)
        if err:
            raise Page(pages.reset_page(csrf, token, err))
        if pw != pw2:
            raise Page(pages.reset_page(csrf, token, "the two passwords differ"))
        self.limited("token_ip", self.client_ip())
        account_id = auth.consume_token(token, "reset")
        if not account_id:
            raise Page(pages.message_page(
                "Link expired", "That reset link is invalid, used or expired. Ask for a new one."),
                400)
        store.set_portal_password(account_id, auth.hash_password(pw))
        auth.end_other_sessions(account_id)
        raise Redirect("/login?msg=reset", auth.clear_cookie_header())

    # -- signed-in pages --------------------------------------------------------
    def account_states(self, session: dict) -> list[tuple[dict, str]]:
        rows = store.game_accounts_for(session["portal_account_id"])
        pending = store.pending_game_account_ids() if rows else set()
        prefixes = common.bot_prefixes(common.load_config(), common.load_raw_config())
        out = []
        for row in rows:
            desired = game.desired_state(row, False, prefixes)
            actual = row.get("enforcement_state") or "unknown"
            if actual == "unknown":
                actual = "playable"
            state = game.display_state(row, desired, actual, row["id"] in pending)
            out.append((row, state))
        return out

    def page_account(self, session, query) -> None:
        session = self.require_session(session)
        acore_ids = [row["acore_account_id"] for row in store.game_accounts_for(session["portal_account_id"])
                     if row.get("acore_account_id")]
        self.send_html(pages.account_page(session, self.account_states(session),
                                          store.enforcement_enabled(), query.get("msg"),
                                          characters=armory.own_characters(acore_ids),
                                          totp_ids=game.totp_ids(acore_ids)))

    def post_resend(self, session, cfg) -> None:
        session = self.require_session(session)
        if not session.get("email_verified_at"):
            self.limited("forgot_email", session["email"])
            self.send_verify_mail(session["portal_account_id"], session["email"], cfg)
        raise Redirect("/account?msg=resent")

    def page_portal_password(self, session) -> None:
        session = self.require_session(session)
        self.send_html(pages.portal_password_page(session))

    def post_portal_password(self, session, form: dict) -> None:
        session = self.require_session(session)
        current = form.get("current") or ""
        pw, pw2 = form.get("password") or "", form.get("password2") or ""
        if not auth.verify_password(current, session["password_hash"]):
            raise Page(pages.portal_password_page(session, "the current password is wrong"))
        err = auth.validate_portal_password(pw)
        if err:
            raise Page(pages.portal_password_page(session, err))
        if pw != pw2:
            raise Page(pages.portal_password_page(session, "the two new passwords differ"))
        store.set_portal_password(session["portal_account_id"], auth.hash_password(pw))
        auth.end_other_sessions(session["portal_account_id"], keep_hash=session["token_hash"])
        raise Redirect("/account?msg=pwchanged")

    def page_game_new(self, session) -> None:
        session = self.require_verified(session)
        self.require_open()
        self.send_html(pages.game_new_page(session))

    def post_game_new(self, session, form: dict, cfg: dict) -> None:
        session = self.require_verified(session)
        self.require_open()
        username = (form.get("username") or "").strip()
        pw, pw2 = form.get("password") or "", form.get("password2") or ""
        prefixes = common.bot_prefixes(common.load_config(), common.load_raw_config())
        err = (game.validate_username(username, prefixes)
               or game.validate_game_password(pw, username, session["email"])
               or ("the two game passwords differ" if pw != pw2 else None))
        if err:
            raise Page(pages.game_new_page(session, username, err))
        if store.requested_count(session["portal_account_id"]) >= MAX_GAME_ACCOUNTS:
            raise Page(pages.game_new_page(
                session, username,
                f"a portal account can request at most {MAX_GAME_ACCOUNTS} game accounts"))
        if store.game_account_by_username(username) or game.lookup_account(username):
            raise Page(pages.game_new_page(session, username, "that name is already taken"))
        game_id = store.insert_game_account(username, session["portal_account_id"], "portal", 0)
        store.enqueue("create", "player", game_account_id=game_id,
                      portal_account_id=session["portal_account_id"], secret=pw,
                      email=session["email"])
        log(f"account {username.upper()} requested by portal account {session['portal_account_id']}")
        raise Redirect("/account?msg=requested")

    def page_game_claim(self, session) -> None:
        session = self.require_verified(session)
        self.require_open()
        self.send_html(pages.game_claim_page(session))

    def post_game_claim(self, session, form: dict) -> None:
        session = self.require_verified(session)
        self.require_open()
        username = (form.get("username") or "").strip()
        pw = form.get("password") or ""
        prefixes = common.bot_prefixes(common.load_config(), common.load_raw_config())
        err = game.validate_username(username, prefixes) or game.validate_claim_password(pw)
        if err:
            raise Page(pages.game_claim_page(session, username, err))
        self.limited("claim_account", session["portal_account_id"])
        self.limited("claim_ip", self.client_ip())
        wrong = "the account name or password is wrong"
        srp = game.account_srp(username)
        if not srp or not srp6.check(username, pw, srp["salt"], srp["verifier"]):
            raise Page(pages.game_claim_page(session, username, wrong))
        if game.is_gm(srp["id"]):
            raise Page(pages.game_claim_page(session, username, "GM accounts cannot be claimed"))
        existing = store.game_account_by_username(username)
        if existing and existing.get("portal_account_id") not in (None, session["portal_account_id"]):
            raise Page(pages.game_claim_page(session, username,
                                             "that account is already claimed by another portal account"))
        if existing:
            store.update_game_account(existing["id"],
                                      portal_account_id=str(session["portal_account_id"]),
                                      acore_account_id=str(srp["id"]))
        else:
            # created outside the portal after it opened: linked as exempt
            store.insert_game_account(username, session["portal_account_id"], "claimed", 1,
                                      acore_account_id=srp["id"])
        log(f"account {username.upper()} claimed by portal account {session['portal_account_id']}")
        raise Redirect("/account?msg=claimed")

    # -- armory ----------------------------------------------------------------
    def route_armory(self, realm_key, name, session, query) -> None:
        realms_ = armory.realm_list()
        if not realm_key:
            if realms_:
                raise Redirect(f"/armory/{realms_[0]['key']}")
            self.send_html(pages.armory_page(realms_, None, None, session))
            return
        r = armory.realm(realm_key)
        if not r:
            self.send_html(pages.message_page("Not found", "There is no such realm.", session), 404)
            return
        if name and name.endswith(".glb"):
            self.serve_model(r, urllib.parse.unquote(name[:-4]))
            return
        if name:
            c = armory.character(r, urllib.parse.unquote(name))
            if not c:
                self.send_html(pages.message_page(
                    "Not found", "No character by that name on this realm, or its owner keeps it "
                                 "out of the armory.", session), 404)
                return
            self.send_html(pages.character_page(r, c, session, model=charmodel.available()))
            return
        try:
            page = int(query.get("page") or 1)
        except ValueError:
            page = 1
        try:
            guild_id = int(query.get("guild") or 0) or None
        except ValueError:
            guild_id = None
        data = armory.list_characters(r, query.get("sort") or "level",
                                      (query.get("dir") or "desc") != "asc",
                                      query.get("q") or "", page, guild_id,
                                      query.get("bracket") or "", query.get("view") or "stats")
        self.send_html(pages.armory_page(realms_, r, data, session, guilds=armory.guilds(r)))

    def post_armory_optout(self, session, form: dict) -> None:
        session = self.require_session(session)
        realm_key = form.get("realm") or ""
        try:
            guid = int(form.get("guid") or 0)
        except ValueError:
            guid = 0
        acore_ids = [row["acore_account_id"] for row in store.game_accounts_for(session["portal_account_id"])
                     if row.get("acore_account_id")]
        mine = {(c["realm"], c["guid"]) for c in armory.own_characters(acore_ids)}
        if (realm_key, guid) not in mine:
            raise Page(pages.message_page("Not found", "That character is not yours.", session), 404)
        armory.set_optout(realm_key, guid, session["portal_account_id"], form.get("hide") == "1")
        raise Redirect("/account")

    # -- per game account ------------------------------------------------------
    def route_game(self, method, game_id, action, session, form, cfg) -> None:
        session = self.require_verified(session)
        row = self.owned_game_account(session, game_id)
        if action == "password" and method == "GET":
            self.send_html(pages.game_password_page(session, row))
        elif action == "password":
            self.post_game_password(session, row, form)
        elif action == "2fa" and method == "GET":
            self.page_game_2fa(session, row)
        elif action == "2fa":
            self.post_game_2fa(session, row, form)
        else:
            self.send_html(pages.message_page("Not found", "There is no such page.", session), 404)

    def post_game_password(self, session, row, form) -> None:
        pw, pw2 = form.get("password") or "", form.get("password2") or ""
        err = (game.validate_game_password(pw, row["username"], session["email"])
               or ("the two passwords differ" if pw != pw2 else None))
        if err:
            raise Page(pages.game_password_page(session, row, err))
        if not row.get("acore_account_id"):
            raise Page(pages.game_password_page(
                session, row, "the game server has not created this account yet"))
        if not common.running_worlds():
            raise Page(pages.game_password_page(
                session, row, "no game server is running right now, try again in a few minutes"))
        action_id = store.enqueue("setpw", "player", game_account_id=row["id"],
                                  portal_account_id=session["portal_account_id"], secret=pw)
        deadline = time.time() + 12
        while time.time() < deadline:
            time.sleep(0.3)
            act = store.action(action_id)
            if act and act["status"] == "done":
                raise Redirect("/account?msg=gamepw")
            if act and act["status"] in ("failed", "expired"):
                raise Page(pages.game_password_page(session, row, act.get("last_error")
                                                    or "the game refused the change"))
        raise Redirect("/account?msg=gamepw_slow")

    def wait_for_action(self, action_id: int, seconds: float = 12) -> dict | None:
        """Poll a queued console action for a short while; None when still pending."""
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(0.3)
            act = store.action(action_id)
            if act and act["status"] in ("done", "failed", "expired"):
                return act
        return None

    # -- two-factor authentication -------------------------------------------
    def page_game_2fa(self, session, row) -> None:
        if not row.get("acore_account_id"):
            raise Page(pages.message_page("Two-factor authentication",
                                          "The game server has not created this account yet.", session))
        if not common.load_secrets().get("totp_master_secret"):
            raise Page(pages.game_2fa_unavailable_page(session, row))
        if game.has_2fa(int(row["acore_account_id"])):
            self.send_html(pages.game_2fa_off_page(session, row))
            return
        secret = totp.new_secret()
        self.send_html(pages.game_2fa_setup_page(session, row, secret, self.otpauth(secret, row)))

    def otpauth(self, secret: str, row: dict) -> str:
        issuer = common.portal_settings(common.load_raw_config())["business_name"] or "AzerothCore"
        return totp.otpauth_uri(secret, row["username"], issuer)

    def post_game_2fa(self, session, row, form: dict) -> None:
        if not row.get("acore_account_id") or not common.load_secrets().get("totp_master_secret"):
            raise Redirect(f"/game/{row['id']}/2fa")
        acore_id = int(row["acore_account_id"])
        step = form.get("step") or ""
        if step == "enable" and not game.has_2fa(acore_id):
            secret = (form.get("secret") or "").strip().upper()
            raw = totp.decode_secret(secret)
            if not raw:
                raise Redirect(f"/game/{row['id']}/2fa")
            uri = self.otpauth(secret, row)
            self.limited("2fa_code", str(acore_id))
            if not totp.verify(raw, form.get("code") or ""):
                raise Page(pages.game_2fa_setup_page(
                    session, row, secret, uri,
                    "that code does not match - check the app shows this key and the phone's clock is right"))
            if not common.running_worlds():
                raise Page(pages.game_2fa_setup_page(
                    session, row, secret, uri,
                    "no game server is running right now, try again in a few minutes"))
            action_id = store.enqueue("2fa_set", "player", game_account_id=row["id"],
                                      portal_account_id=session["portal_account_id"], secret=secret)
            act = self.wait_for_action(action_id)
            if act and act["status"] == "done":
                log(f"2fa enabled for {row['username']} by portal account {session['portal_account_id']}")
                raise Redirect("/account?msg=2fa_on")
            if act:
                raise Page(pages.game_2fa_setup_page(session, row, secret, uri,
                                                     act.get("last_error") or "the game refused the change"))
            raise Redirect("/account?msg=2fa_slow")
        if step == "disable" and game.has_2fa(acore_id):
            self.limited("2fa_off", str(session["portal_account_id"]))
            account = store.portal_account_by_id(session["portal_account_id"])
            if not account or not auth.verify_password(form.get("portal_password") or "",
                                                       account["password_hash"]):
                raise Page(pages.game_2fa_off_page(session, row, "the portal password is wrong"))
            if not common.running_worlds():
                raise Page(pages.game_2fa_off_page(
                    session, row, "no game server is running right now, try again in a few minutes"))
            action_id = store.enqueue("2fa_off", "player", game_account_id=row["id"],
                                      portal_account_id=session["portal_account_id"])
            act = self.wait_for_action(action_id)
            if act and act["status"] == "done":
                log(f"2fa disabled for {row['username']} by portal account {session['portal_account_id']}")
                raise Redirect("/account?msg=2fa_off")
            if act:
                raise Page(pages.game_2fa_off_page(session, row,
                                                   act.get("last_error") or "the game refused the change"))
            raise Redirect("/account?msg=2fa_slow")
        raise Redirect(f"/game/{row['id']}/2fa")

    # -- health ---------------------------------------------------------------
    def api_health(self) -> None:
        out = {"ok": True, "uptime_seconds": int(time.time() - STARTED)}
        try:
            counts = store.action_counts()
            out["enforcement_enabled"] = store.enforcement_enabled()
            out["pending_actions"] = counts.get("pending", 0) + counts.get("running", 0)
            out["failed_actions"] = counts.get("failed", 0)
        except db.Error as exc:
            out["ok"] = False
            out["error"] = str(exc)
        out["donations_configured"] = paypal_api.configured()
        try:
            out["worlds_running"] = len(common.running_worlds())
        except common.ConfigError as exc:
            out["worlds_running"] = 0
            out["error"] = str(exc)
        self.send_json(out, 200 if out["ok"] else 503)

