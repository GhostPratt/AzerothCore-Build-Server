"""
Server-rendered HTML for the portal. No JavaScript, no templates engine:
each page is a function returning a string, every value goes through
html.escape, and the layout copies acbuild's look (same fonts and tokens,
see static/portal.css).
"""

from __future__ import annotations

import re
from html import escape as esc
from pathlib import Path

import common
from portal import armory, qr

CONTENT_DIR = Path(__file__).resolve().parent / "content"
import json

FONTS = ("https://fonts.googleapis.com/css2?family=Inter:wght@400;500;550;600;650"
         "&family=JetBrains+Mono:wght@400;500;600&display=swap")

# ?msg=<key> after a redirect; fixed texts so the query string carries no prose
FLASH = {
    "verified": ("ok", "Your email address is confirmed."),
    "verify_failed": ("err", "That confirmation link is invalid or has expired. Sign in and ask "
                             "for a new one."),
    "resent": ("ok", "A new confirmation mail is on its way."),
    "reset": ("ok", "Your password was changed. Sign in with the new one."),
    "pwchanged": ("ok", "Your portal password was changed."),
    "gamepw": ("ok", "The game password was changed."),
    "2fa_on": ("ok", "Two-factor authentication is on. The game asks for a code at every sign-in."),
    "2fa_off": ("ok", "Two-factor authentication is off."),
    "2fa_slow": ("warn", "The game server has not confirmed the change yet - check back in a minute."),
    "gamepw_slow": ("warn", "The server has not answered yet. It will still apply the change; "
                            "try the new password in a minute."),
    "claimed": ("ok", "The game account is now linked to this portal account."),
    "requested": ("ok", "The game account is requested. The game server creates it within a "
                        "minute - refresh to see it turn active."),
    "logged_out": ("ok", "You are signed out."),
    "not_open": ("warn", "Game accounts are not open yet."),
    "contact_sent": ("ok", "Your message was sent. We answer by email."),
    "contact_failed": ("err", "The message could not be sent right now. Please email us "
                              "directly instead."),
    "tip_thanks": ("ok", "Thank you - the donation went through. It keeps the lights on."),
    "tip_cancelled": ("warn", "No donation was taken."),
    "tip_failed": ("err", "PayPal could not complete the donation. Nothing was charged."),
}

STATE_CLASS = {
    "active": "chip-ok",
    "inactive": "chip-warn",
    "blocked by moderation ban": "chip-err",
    "exempt": "",
    "pending": "",
}


def layout(title: str, body: str, session: dict | None = None, flash: str | None = None,
           wide: bool = False) -> str:
    settings = common.portal_settings(common.load_raw_config())
    business = settings["business_name"] or "player portal"
    nav = ('<nav class="nav"><a href="/">Home</a><a href="/armory">Armory</a><a href="/about">About</a>'
           '<a class="btn btn-sm" href="/login">Sign in</a>'
           '<a class="btn btn-sm btn-primary" href="/signup">Create account</a></nav>')
    if session:
        nav = (f'<nav class="nav"><a href="/">Home</a><a href="/armory">Armory</a>'
               f'<a href="/account">My game accounts</a>'
               f'<span class="faint">{esc(session["email"])}</span>'
               f'<form method="post" action="/logout" class="inline">'
               f'<input type="hidden" name="csrf" value="{esc(session["csrf_token"])}">'
               f'<button class="btn btn-sm btn-ghost" type="submit">Sign out</button></form></nav>')
    flash_html = ""
    if flash in FLASH:
        kind, text = FLASH[flash]
        flash_html = f'<div class="flash flash-{kind}">{esc(text)}</div>'
    return f"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} - player portal</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="{FONTS}" rel="stylesheet">
<link rel="stylesheet" href="/static/portal.css">
</head>
<body>
<header class="topbar">
  <div class="brand"><div class="brand-mark">&#9670;</div>
    <a href="/" class="brand-link"><div class="brand-name">{esc(business)}</div><div class="brand-sub">Wrath of the Lich King private realms</div></a>
  </div>
  {nav}
</header>
<main class="wrap{" wrap-wide" if wide else ""}">
{flash_html}
{body}
</main>
<footer class="footer">
  <span>{esc(business)}</span>
  <a href="/armory">Armory</a>
  <a href="/about">About</a>
  <a href="/download">Game client</a>
  <a href="/donate">Donate</a>
  <a href="/contact">Contact</a>
</footer>
<script src="/static/scroll.js" defer></script>
</body>
</html>
"""


def errbox(error: str | None) -> str:
    return f'<div class="errbox">{esc(error)}</div>' if error else ""


def field(label: str, name: str, kind: str = "text", value: str = "", hint: str = "",
          attrs: str = "") -> str:
    return (f'<div class="field"><label class="field-label" for="{esc(name)}">{esc(label)}</label>'
            f'<input class="input" id="{esc(name)}" name="{esc(name)}" type="{kind}" '
            f'value="{esc(value)}" {attrs}>'
            + (f'<div class="field-hint">{esc(hint)}</div>' if hint else "")
            + "</div>")


def hidden(name: str, value: str) -> str:
    return f'<input type="hidden" name="{esc(name)}" value="{esc(value)}">'


def message_page(title: str, text: str, session=None) -> str:
    return layout(title, f'<section class="card"><h1>{esc(title)}</h1><p>{esc(text)}</p>'
                         f'<p><a class="btn" href="/">Back</a></p></section>', session)


# --------------------------------------------------------------------------
# anonymous pages
# --------------------------------------------------------------------------


def signin_page(csrf: str, error: str | None = None, flash: str | None = None,
                email: str = "") -> str:
    body = f"""<section class="card">
<h1>Sign in</h1>
{errbox(error)}
<form method="post" action="/login">
{hidden("csrf", csrf)}
{field("email", "email", "email", email, attrs='autocomplete="username" required maxlength="254"')}
{field("password", "password", "password", "", attrs='autocomplete="current-password" required')}
<div class="actions"><button class="btn btn-primary" type="submit">Sign in</button>
<a class="btn btn-ghost" href="/forgot">Forgot password</a></div>
</form>
<p class="faint">No account yet? <a href="/signup">Sign up</a>. New here? <a href="/">Read about the realms</a>.</p>
</section>"""
    return layout("Sign in", body, None, flash)


def signup_page(csrf: str, email: str = "", error: str | None = None) -> str:
    body = f"""<section class="card">
<h1>Sign up</h1>
<p class="dim">A portal account holds your game accounts. Both are free. You confirm the
address by email before you can request or claim a game account.</p>
{errbox(error)}
<form method="post" action="/signup">
{hidden("csrf", csrf)}
{field("email", "email", "email", email, attrs='autocomplete="username" required maxlength="254"')}
{field("password", "password", "password", "", "8 to 128 characters. This is the portal password, not the game password.", 'autocomplete="new-password" required minlength="8" maxlength="128"')}
{field("repeat password", "password2", "password", "", attrs='autocomplete="new-password" required')}
<div class="actions"><button class="btn btn-primary" type="submit">Create portal account</button>
<a class="btn btn-ghost" href="/login">Sign in instead</a></div>
</form>
</section>"""
    return layout("Sign up", body)


def signup_done_page(mail_failed: bool = False) -> str:
    text = ("Check your inbox for a confirmation link. It works for 24 hours."
            if not mail_failed else
            "The account exists, but the confirmation mail could not be sent right now. "
            "Sign in later and use the 'resend confirmation' button.")
    return layout("Check your inbox",
                  f'<section class="card"><h1>Almost there</h1><p>{esc(text)}</p>'
                  f'<p><a class="btn" href="/login">Sign in</a></p></section>')


def forgot_page(csrf: str, error: str | None = None, done: bool = False) -> str:
    if done:
        body = ('<section class="card"><h1>Reset link sent</h1><p>If that address has a '
                'portal account, a reset link is on its way. It works for one hour.</p>'
                '<p><a class="btn" href="/login">Back to sign in</a></p></section>')
        return layout("Reset link sent", body)
    body = f"""<section class="card">
<h1>Forgot password</h1>
{errbox(error)}
<form method="post" action="/forgot">
{hidden("csrf", csrf)}
{field("email", "email", "email", "", attrs='autocomplete="username" required maxlength="254"')}
<div class="actions"><button class="btn btn-primary" type="submit">Send reset link</button>
<a class="btn btn-ghost" href="/login">Back</a></div>
</form>
</section>"""
    return layout("Forgot password", body)


def reset_page(csrf: str, token: str, error: str | None = None) -> str:
    body = f"""<section class="card">
<h1>Choose a new password</h1>
{errbox(error)}
<form method="post" action="/reset">
{hidden("csrf", csrf)}{hidden("token", token)}
{field("new password", "password", "password", "", "8 to 128 characters.", 'autocomplete="new-password" required minlength="8" maxlength="128"')}
{field("repeat password", "password2", "password", "", attrs='autocomplete="new-password" required')}
<div class="actions"><button class="btn btn-primary" type="submit">Set password</button></div>
</form>
</section>"""
    return layout("Reset password", body)


# --------------------------------------------------------------------------
# signed-in pages
# --------------------------------------------------------------------------


def game_card(row: dict, state: str, csrf: str, verified: bool, enabled: bool,
              totp: bool = False) -> str:
    # "exempt" is the admin's word for an account the portal leaves alone
    shown = "active" if state == "exempt" else state
    chip = f'<span class="chip {STATE_CLASS.get(shown, "")}">{esc(shown)}</span>'
    if totp:
        chip += '<span class="chip chip-ok">2FA on</span>'
    facts = []
    if state == "inactive":
        facts.append("this account has been deactivated - use the contact page if that is a mistake")
    if row.get("last_error") and row["last_error"] != "waiting for a worldserver":
        facts.append(f"last problem: {row['last_error']}")
    elif row.get("last_error"):
        facts.append("no game server is running right now; the change is queued")

    buttons = []
    disabled = "" if (verified and enabled) else "disabled"
    if row.get("acore_account_id"):
        buttons.append(f'<a class="btn {"btn-disabled" if disabled else ""}" '
                       f'href="/game/{row["id"]}/password">Change game password</a>')
        buttons.append(f'<a class="btn {"btn-disabled" if disabled else ""}" '
                       f'href="/game/{row["id"]}/2fa">{"Turn off 2FA" if totp else "Set up 2FA"}</a>')
    return (f'<div class="game"><div class="game-head"><span class="mono name">'
            f'{esc(row["username"])}</span>{chip}</div>'
            + "".join(f'<div class="faint">{esc(f)}</div>' for f in facts)
            + f'<div class="actions">{"".join(buttons)}</div></div>')


def own_characters_block(session: dict, chars: list[dict]) -> str:
    if not chars:
        return ""
    csrf = session["csrf_token"]
    rows = "".join(
        f'<tr><td><a href="/armory/{esc(c["realm"])}/{esc(c["name"])}">{esc(c["name"])}</a></td>'
        f'<td>{c["level"]} {esc(c["race_name"])} {esc(c["class_name"])}</td><td>{esc(c["realm_name"])}</td>'
        f'<td><form method="post" action="/account/armory" class="inline">{hidden("csrf", csrf)}'
        f'{hidden("realm", c["realm"])}{hidden("guid", str(c["guid"]))}{hidden("hide", "0" if c["hidden"] else "1")}'
        f'<button class="btn btn-sm" type="submit">{"Show in armory" if c["hidden"] else "Hide from armory"}</button></form></td></tr>'
        for c in chars)
    return (f'<section class="card"><h1>Your characters</h1><p class="dim">Every character is listed '
            f'in the public armory by name only. Hide any you would rather keep private.</p>'
            f'<div class="tablewrap"><table class="list"><thead><tr><th>name</th><th></th><th>realm</th><th></th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div></section>')


def account_page(session: dict, accounts: list[tuple[dict, str]], enabled: bool,
                 flash: str | None = None,
                 characters: list[dict] | None = None, totp_ids: set | None = None) -> str:
    csrf = session["csrf_token"]
    verified = bool(session.get("email_verified_at"))
    banners = []
    if not verified:
        banners.append(
            '<div class="flash flash-warn">Your email address is not confirmed yet - the game '
            'account actions are disabled until it is. '
            f'<form method="post" action="/account/resend" class="inline">{hidden("csrf", csrf)}'
            '<button class="btn btn-sm" type="submit">Resend confirmation</button></form></div>')
    if not enabled:
        banners.append('<div class="flash flash-warn">Game accounts are not open yet. Requesting '
                       'and claiming them is disabled until they are.</div>')
    cards = "".join(game_card(row, state, csrf, verified, enabled,
                              totp=row.get("acore_account_id") in (totp_ids or set()))
                    for row, state in accounts)
    if not cards:
        cards = '<p class="dim">No game accounts yet.</p>'
    ok = verified and enabled
    links = (f'<a class="btn btn-primary {"" if ok else "btn-disabled"}" href="/game/new">'
             f'Request new account</a>'
             f'<a class="btn {"" if ok else "btn-disabled"}" href="/game/claim">Claim an account</a>'
             f'<a class="btn btn-ghost" href="/account/password">Change portal password</a>'
             f'<a class="btn btn-ghost" href="/donate">Donate</a>')
    body = (f'{"".join(banners)}<section class="card"><h1>My game accounts</h1>{cards}'
            f'<div class="actions mt">{links}</div>'
            '<p class="faint mt">The game treats the account name and '
            'password as case-insensitive, and a game password can only be changed here. '
            'Game accounts are free.</p>'
            '</section>')
    body += own_characters_block(session, characters or [])
    return layout("My game accounts", body, session, flash)


def portal_password_page(session: dict, error: str | None = None) -> str:
    csrf = session["csrf_token"]
    body = f"""<section class="card">
<h1>Change portal password</h1>
{errbox(error)}
<form method="post" action="/account/password">
{hidden("csrf", csrf)}
{field("current password", "current", "password", "", attrs='autocomplete="current-password" required')}
{field("new password", "password", "password", "", "8 to 128 characters.", 'autocomplete="new-password" required minlength="8" maxlength="128"')}
{field("repeat new password", "password2", "password", "", attrs='autocomplete="new-password" required')}
<div class="actions"><button class="btn btn-primary" type="submit">Change password</button>
<a class="btn btn-ghost" href="/account">Back</a></div>
</form>
</section>"""
    return layout("Change portal password", body, session)


GAME_RULES = ("Up to 16 letters, digits, '.', '-' or '_'. Both the name and the password are "
              "case-insensitive in the game.")
PASSWORD_RULES = ("10 to 16 characters with at least one digit and one punctuation character, no "
                  "spaces; not a common password and not your account name or email address. "
                  "Letter case does not count: the game ignores it.")


def game_new_page(session: dict, username: str = "", error: str | None = None) -> str:
    csrf = session["csrf_token"]
    body = f"""<section class="card">
<h1>Request a new game account</h1>
<p class="dim">The account is created on the game server, usually within a minute, and works on
every realm. It is free.</p>
{errbox(error)}
<form method="post" action="/game/new">
{hidden("csrf", csrf)}
{field("account name", "username", "text", username, GAME_RULES, 'autocomplete="off" required maxlength="16" pattern="[A-Za-z0-9._-]{{1,16}}"')}
{field("game password", "password", "password", "", PASSWORD_RULES, 'autocomplete="new-password" required minlength="10" maxlength="16"')}
{field("repeat game password", "password2", "password", "", attrs='autocomplete="new-password" required minlength="10" maxlength="16"')}
<div class="actions"><button class="btn btn-primary" type="submit">Create game account</button>
<a class="btn btn-ghost" href="/account">Back</a></div>
</form>
</section>"""
    return layout("Request new account", body, session)


def game_claim_page(session: dict, username: str = "", error: str | None = None) -> str:
    csrf = session["csrf_token"]
    body = f"""<section class="card">
<h1>Claim an existing game account</h1>
<p class="dim">Prove you own a game account by entering its name and password. Nothing about the
account changes; it is only linked to this portal account.</p>
{errbox(error)}
<form method="post" action="/game/claim">
{hidden("csrf", csrf)}
{field("account name", "username", "text", username, attrs='autocomplete="off" required maxlength="16"')}
{field("game password", "password", "password", "", "Case-insensitive in the game.", 'autocomplete="off" required maxlength="16"')}
<div class="actions"><button class="btn btn-primary" type="submit">Claim</button>
<a class="btn btn-ghost" href="/account">Back</a></div>
</form>
</section>"""
    return layout("Claim account", body, session)


def game_password_page(session: dict, row: dict, error: str | None = None) -> str:
    csrf = session["csrf_token"]
    body = f"""<section class="card">
<h1>Change game password</h1>
<p class="dim">For the game account <span class="mono">{esc(row["username"])}</span>. The change is
made by the game server itself, so a server has to be running.</p>
{errbox(error)}
<form method="post" action="/game/{row["id"]}/password">
{hidden("csrf", csrf)}
{field("new game password", "password", "password", "", PASSWORD_RULES, 'autocomplete="new-password" required minlength="10" maxlength="16"')}
{field("repeat new game password", "password2", "password", "", attrs='autocomplete="new-password" required minlength="10" maxlength="16"')}
<div class="actions"><button class="btn btn-primary" type="submit">Change game password</button>
<a class="btn btn-ghost" href="/account">Back</a></div>
</form>
</section>"""
    return layout("Change game password", body, session)


def game_2fa_setup_page(session: dict, row: dict, secret_b32: str, uri: str,
                        error: str | None = None) -> str:
    csrf = session["csrf_token"]
    groups = " ".join(secret_b32[i:i + 4] for i in range(0, len(secret_b32), 4))
    body = f"""<section class="card">
<h1>Set up two-factor authentication</h1>
<p class="dim">For the game account <span class="mono">{esc(row["username"])}</span>. Once it is on,
the game asks for a six-digit code from your authenticator app at every sign-in, after the
password. Lose the device and you lose the account until you turn 2FA off here.</p>
{errbox(error)}
<div class="twofa">
<div class="twofa-qr">{qr.svg(uri)}</div>
<div class="twofa-text">
<p>Scan the code with an authenticator app (Aegis, Google Authenticator, Authy, 1Password and
the like), or type the key in by hand:</p>
<p class="mono twofa-key">{esc(groups)}</p>
<p class="faint">Time based, SHA-1, six digits, 30 seconds - the defaults everywhere.</p>
</div>
</div>
<form method="post" action="/game/{row["id"]}/2fa">
{hidden("csrf", csrf)}
{hidden("secret", secret_b32)}
{hidden("step", "enable")}
{field("code from the app", "code", "text", "", "Confirms the app has the right key before anything changes.", 'autocomplete="one-time-code" inputmode="numeric" pattern="[0-9 ]{6,7}" required')}
<div class="actions"><button class="btn btn-primary" type="submit">Turn on 2FA</button>
<a class="btn btn-ghost" href="/account">Cancel</a></div>
</form>
</section>"""
    return layout("Two-factor authentication", body, session)


def game_2fa_off_page(session: dict, row: dict, error: str | None = None) -> str:
    csrf = session["csrf_token"]
    body = f"""<section class="card">
<h1>Turn off two-factor authentication</h1>
<p class="dim">The game account <span class="mono">{esc(row["username"])}</span> asks for an
authenticator code at sign-in. Turning that off needs your portal password, not a code - this is
also the way back in if the device is lost.</p>
{errbox(error)}
<form method="post" action="/game/{row["id"]}/2fa">
{hidden("csrf", csrf)}
{hidden("step", "disable")}
{field("portal password", "portal_password", "password", "", attrs='autocomplete="current-password" required')}
<div class="actions"><button class="btn btn-danger" type="submit">Turn off 2FA</button>
<a class="btn btn-ghost" href="/account">Cancel</a></div>
</form>
</section>"""
    return layout("Two-factor authentication", body, session)


def game_2fa_unavailable_page(session: dict, row: dict) -> str:
    return message_page("Two-factor authentication",
                        "Two-factor authentication is not switched on for these realms yet.", session)


# --------------------------------------------------------------------------
# public pages
# --------------------------------------------------------------------------


def content_text(name: str) -> str:
    """portal/content/<name>.txt with the {placeholders} filled from the config."""
    settings = common.portal_settings(common.load_raw_config())
    try:
        text = (CONTENT_DIR / f"{name}.txt").read_text()
    except OSError:
        text = f"# {name}\n\nThis page has not been written yet (portal/content/{name}.txt)."
    values = {
        "business_name": settings["business_name"] or "this service",
        "contact_email": settings["contact_email"] or settings["support_email"] or "the contact form",
        "base_url": settings["base_url"],
        "realmlist": realmlist_host(),
    }
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def inline(text: str) -> str:
    """Escape text, turning [label](https://url) into links. Only http(s) urls."""
    out, pos = [], 0
    for m in LINK_RE.finditer(text):
        out.append(esc(text[pos:m.start()]))
        out.append(f'<a href="{esc(m.group(2))}" rel="noopener">{esc(m.group(1))}</a>')
        pos = m.end()
    out.append(esc(text[pos:]))
    return "".join(out)


def render_text(text: str) -> str:
    """Plain text to HTML: '# ' lines are headings, '- ' lines are list items,
    blank lines separate paragraphs, [label](url) is a link. Everything is escaped."""
    out, para, items = [], [], []

    def flush():
        if para:
            out.append("<p>" + inline(" ".join(para)) + "</p>")
            para.clear()
        if items:
            out.append("<ul>" + "".join(f"<li>{inline(i)}</li>" for i in items) + "</ul>")
            items.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
        elif stripped.startswith("# "):
            flush()
            out.append(f"<h2>{esc(stripped[2:])}</h2>")
        elif stripped.startswith("- "):
            if para:
                flush()
            items.append(stripped[2:])
        else:
            if items:
                flush()
            para.append(stripped)
    flush()
    return "".join(out)


def text_page(title: str, name: str, session=None) -> str:
    body = f'<section class="card prose"><h1>{esc(title)}</h1>{render_text(content_text(name))}</section>'
    return layout(title, body, session)


def contact_page(csrf: str, values: dict | None = None, error: str | None = None,
                 session=None, flash: str | None = None) -> str:
    values = values or {}
    settings = common.portal_settings(common.load_raw_config())
    email = settings["contact_email"] or settings["support_email"]
    business = settings["business_name"] or "us"
    direct = (f'<p class="dim">You can also email {esc(business)} directly at '
              f'<a href="mailto:{esc(email)}">{esc(email)}</a>.</p>' if email else "")
    body = f"""<section class="card">
<h1>Contact</h1>
<p class="dim">Questions about an account or the realms: send a message and we answer by
email, usually within two business days.</p>
{direct}
{errbox(error)}
<form method="post" action="/contact">
{hidden("csrf", csrf)}
{field("your name", "name", "text", values.get("name", ""), attrs='required maxlength="100"')}
{field("your email", "email", "email", values.get("email", ""), "We reply to this address.", 'required maxlength="254"')}
<div class="field"><label class="field-label" for="message">message</label>
<textarea class="input textarea" id="message" name="message" required maxlength="4000" rows="7">{esc(values.get("message", ""))}</textarea>
<div class="field-hint">Name the game account if it is about one.</div></div>
<div class="actions"><button class="btn btn-primary" type="submit">Send</button></div>
</form>
</section>"""
    return layout("Contact", body, session, flash)


# --------------------------------------------------------------------------
# the front page
# --------------------------------------------------------------------------


def realmlist_host() -> str:
    raw = common.load_raw_config()
    settings = common.portal_settings(raw)
    host = settings.get("realmlist_host") or ""
    if not host:
        first = (raw.get("instances") or [{}])[0]
        host = ((first.get("realm") or {}).get("address")) or raw.get("realm_address") or ""
    return host or "the address on the Download page"


def home_content() -> dict:
    """portal/content/home.json with the {placeholders} filled from the config."""
    settings = common.portal_settings(common.load_raw_config())
    values = {"business_name": settings["business_name"] or "us",
              "realmlist": realmlist_host()}

    def fill(value):
        if isinstance(value, str):
            for k, v in values.items():
                value = value.replace("{" + k + "}", v)
            return value
        if isinstance(value, list):
            return [fill(v) for v in value]
        if isinstance(value, dict):
            return {k: fill(v) for k, v in value.items()}
        return value

    try:
        data = json.loads((CONTENT_DIR / "home.json").read_text())
    except (OSError, ValueError):
        data = {"headline": "Welcome", "subline": "portal/content/home.json is missing or "
                                                  "invalid.", "features": [], "realms": [],
                "connect_steps": []}
    return fill(data)


def home_page(session: dict | None = None, flash: str | None = None) -> str:
    c = home_content()
    signed_in = bool(session)
    primary = (f'<a class="btn btn-primary btn-lg" href="/account">My game accounts</a>' if signed_in
               else f'<a class="btn btn-primary btn-lg" href="/signup">{esc(c.get("cta_primary", "Create an account"))}</a>')
    secondary = ("" if signed_in else
                 f'<a class="btn btn-lg" href="/login">{esc(c.get("cta_secondary", "Sign in"))}</a>')
    features = "".join(
        f'<div class="feat"><h3>{esc(f.get("title", ""))}</h3><p>{esc(f.get("text", ""))}</p></div>'
        for f in c.get("features") or [])
    realms = "".join(
        f'<div class="realm"><div class="realm-head"><h3>{esc(r.get("name", ""))}</h3>'
        f'<span class="chip chip-accent">{esc(r.get("tag", ""))}</span></div>'
        f'<p>{esc(r.get("text", ""))}</p></div>'
        for r in c.get("realms") or [])
    steps = "".join(f"<li>{inline(st)}</li>" for st in c.get("connect_steps") or [])
    addons = "".join(
        f'<div class="feat"><h3><a href="{esc(a.get("url", "#"))}" rel="noopener">{esc(a.get("name", ""))}</a>'
        + (f' <span class="faint">by {esc(a["by"])}</span>' if a.get("by") else "") + "</h3>"
        f'<p>{esc(a.get("text", ""))}</p></div>'
        for a in c.get("addons") or [])
    addons_block = (f"""<section class="block">
<h2>{esc(c.get("addons_title", "Addons"))}</h2>
<p class="dim">{esc(c.get("addons_intro", ""))}</p>
<div class="feat-grid">{addons}</div>
</section>""" if addons else "")
    body = f"""<section class="hero">
<div class="eyebrow">{esc(c.get("eyebrow", ""))}</div>
<h1>{esc(c.get("headline", ""))}</h1>
<p class="lead">{esc(c.get("subline", ""))}</p>
<div class="actions hero-actions">{primary}{secondary}</div>
</section>
<section class="block">
<h2>{esc(c.get("features_title", "What makes it different"))}</h2>
<div class="feat-grid">{features}</div>
</section>
<section class="block">
<h2>{esc(c.get("realms_title", "The realms"))}</h2>
<div class="realm-grid">{realms}</div>
</section>
{addons_block}
<section class="block card">
<h2>{esc(c.get("connect_title", "How to join"))}</h2>
<ol class="steps">{steps}</ol>
<div class="actions">{primary}{secondary}</div>
<p class="faint mt">{esc(c.get("closing", ""))}</p>
</section>"""
    return layout("Home", body, session, flash, wide=True)


# --------------------------------------------------------------------------
# donations
# --------------------------------------------------------------------------

TIP_PRESETS = ("3", "5", "10", "20")


def tip_page(csrf: str, session=None, error: str | None = None, flash: str | None = None,
             amount: str = "", message: str = "") -> str:
    settings = common.portal_settings(common.load_raw_config())
    business = settings["business_name"] or "the realms"
    presets = "".join(
        f'<button class="btn" type="submit" name="amount" value="{p}">${p}</button>' for p in TIP_PRESETS)
    body = f"""<section class="card">
<h1>Donate</h1>
<p class="dim">The realms are free to play. Donations pay for the hardware, the line and the next
module. Entirely optional, any amount from $1, one-time, through PayPal - no PayPal account is
needed to pay by card.</p>
{errbox(error)}
<form method="post" action="/tip">
{hidden("csrf", csrf)}
<div class="field"><span class="field-label">pick an amount</span>
<div class="actions">{presets}</div></div>
{field("or your own amount (USD)", "custom", "text", amount, "1 to 500, whole dollars or cents.", 'inputmode="decimal" maxlength="7" autocomplete="off"')}
{field("a note for us (optional)", "message", "text", message, attrs='maxlength="200" autocomplete="off"')}
<div class="actions"><button class="btn btn-primary" type="submit" name="amount" value="custom">Donate the amount above</button>
<a class="btn btn-ghost" href="/">Back</a></div>
</form>
<p class="faint mt">Donations go to {esc(business)} and are not refundable. They do not buy anything
in the game and do not change any account's standing.</p>
</section>"""
    return layout("Donate", body, session, flash)

# --------------------------------------------------------------------------
# armory
# --------------------------------------------------------------------------

BASE_COLUMNS = [("name", "Name"), ("level", "Level"), ("race", "Race"), ("class", "Class"),
                ("guild", "Guild")]
LIST_COLUMNS = BASE_COLUMNS + [("kills", "Kills")] + armory.STAT_COLUMNS      # the stats view
PVP_LIST_COLUMNS = BASE_COLUMNS + armory.PVP_COLUMNS                           # the PvP view


def fmt_stat(value) -> str:
    if value in (None, ""):
        return "-"
    try:
        f = float(value)
    except ValueError:
        return esc(str(value))
    return f"{f:.1f}" if f != int(f) else f"{int(f):,}"


def armory_page(realm_list: list[dict], r: dict | None, data: dict | None, session=None,
                guilds: list[dict] | None = None) -> str:
    tabs = "".join(
        f'<a class="tab{" on" if r and x["key"] == r["key"] else ""}" href="/armory/{esc(x["key"])}">{esc(x["name"])}</a>'
        for x in realm_list)
    if not r or data is None:
        body = f'<section class="card"><h1>Armory</h1><div class="tabs">{tabs}</div><p class="dim">Pick a realm.</p></section>'
        return layout("Armory", body, session, wide=True)
    sort, desc, q = data["sort"], data["desc"], data["search"]
    guild_id, bracket = data.get("guild_id"), data.get("bracket") or ""
    view = data.get("view") or "stats"
    pvp = view == "pvp"
    columns = PVP_LIST_COLUMNS if pvp else LIST_COLUMNS
    value_cols = armory.PVP_COLUMNS if pvp else [("kills", "Kills")] + armory.STAT_COLUMNS
    qs = ("&amp;q=" + esc(q) if q else "") + (f"&amp;guild={guild_id}" if guild_id else "") \
        + (f"&amp;bracket={esc(bracket)}" if bracket else "") + ("&amp;view=pvp" if pvp else "")
    # the other view keeps the filters but drops a sort column it does not have
    filters = ("&amp;q=" + esc(q) if q else "") + (f"&amp;guild={guild_id}" if guild_id else "") \
        + (f"&amp;bracket={esc(bracket)}" if bracket else "")
    views = (f'<a class="tab{"" if pvp else " on"}" href="/armory/{esc(r["key"])}?{filters.replace("&amp;", "", 1) if filters else ""}">Character stats</a>'
             f'<a class="tab{" on" if pvp else ""}" href="/armory/{esc(r["key"])}?view=pvp{filters}">PvP</a>')
    guild_options = '<option value="">every guild</option>' + "".join(
        f'<option value="{g["id"]}"{" selected" if g["id"] == guild_id else ""}>{esc(g["name"])} ({g["members"]})</option>'
        for g in guilds or [])
    bracket_options = '<option value="">all levels</option>' + "".join(
        f'<option value="{b}"{" selected" if b == bracket else ""}>{b}</option>' for b in armory.BRACKETS)
    guild_name = next((g["name"] for g in guilds or [] if g["id"] == guild_id), None)

    def head(col, label):
        on = col == sort
        nxt = "asc" if (on and desc) else "desc"
        arrow = (" &#9660;" if desc else " &#9650;") if on else ""
        return (f'<th class="{"on" if on else ""}"><a href="/armory/{esc(r["key"])}?sort={col}&amp;dir={nxt}{qs}">'
                f'{esc(label)}{arrow}</a></th>')
    heads = "".join(head(c, l) for c, l in columns)
    rows = []
    for c in data["rows"]:
        cells = [f'<td class="name"><a href="/armory/{esc(r["key"])}/{esc(c["name"])}">{esc(c["name"])}</a>'
                 + (' <span class="dot on" title="online"></span>' if c["online"] else "")
                 + "</td>",
                 f'<td>{c["level"]}</td><td>{esc(c["race_name"])}</td>'
                 f'<td class="cls c{c["class"]}">{esc(c["class_name"])}</td>'
                 + (f'<td><a href="/armory/{esc(r["key"])}?guild={int(c["guild_id"])}" title="everyone in this guild">{esc(c["guild"])}</a></td>'
                    if c.get("guild") and c.get("guild_id") else "<td>-</td>")]
        cells += [f'<td class="num">{fmt_stat(c.get(col))}</td>' for col, _ in value_cols]
        rows.append("<tr>" + "".join(cells) + "</tr>")
    pages_html = ""
    if data["pages"] > 1:
        links = []
        for p in range(1, data["pages"] + 1):
            if p == data["page"]:
                links.append(f'<span class="pg on">{p}</span>')
            elif abs(p - data["page"]) <= 3 or p in (1, data["pages"]):
                links.append(f'<a class="pg" href="/armory/{esc(r["key"])}?sort={sort}&amp;dir={"desc" if desc else "asc"}'
                             f'&amp;page={p}{qs}">{p}</a>')
            elif links and links[-1] != '<span class="pg">…</span>':
                links.append('<span class="pg">…</span>')
        pages_html = f'<div class="pager">{"".join(links)}</div>'
    empty = f'<tr><td colspan="{len(columns)}" class="dim">No characters match.</td></tr>'
    body = f"""<section class="card">
<div class="armory-head"><h1>Armory</h1>
<form method="get" action="/armory/{esc(r["key"])}" class="inline search">
{hidden("sort", sort)}{hidden("dir", "desc" if desc else "asc")}{hidden("view", "pvp") if pvp else ""}
<select class="input" name="guild" title="guild">{guild_options}</select>
<select class="input" name="bracket" title="level bracket">{bracket_options}</select>
<input class="input" type="text" name="q" value="{esc(q)}" placeholder="name starts with…" maxlength="12">
<button class="btn" type="submit">Filter</button>
{'<a class="btn btn-ghost" href="/armory/' + esc(r["key"]) + ('?view=pvp' if pvp else '') + '">Clear</a>' if (q or guild_id or bracket) else ''}</form></div>
<div class="tabs">{tabs}</div>
<div class="tabs views">{views}</div>
<p class="faint">{data["total"]:,} characters on {esc(r["name"])}{(" in &lt;" + esc(guild_name) + "&gt;") if guild_name else ""}{(" at levels " + esc(bracket)) if bracket else ""}. Click a column to sort. {"Kills are lifetime honorable kills; the BG columns add up every recorded battleground (killing blows, deaths, kills, damage and healing are the character's own), arena rating is the character's best team." if pvp else "Stats are the values after gear, buffs and talents at the character's last save (every 15 minutes while online)."}</p>
<div class="tablewrap"><table class="list"><thead><tr>{heads}</tr></thead><tbody>{"".join(rows) or empty}</tbody></table></div>
{pages_html}
</section>"""
    return layout(f"Armory - {r['name']}", body, session, wide=True)


RACE_ICON = {1: "human", 2: "orc", 3: "dwarf", 4: "nightelf", 5: "scourge", 6: "tauren", 7: "gnome",
             8: "troll", 10: "bloodelf", 11: "draenei"}
CLASS_ICON = {1: "warrior", 2: "paladin", 3: "hunter", 4: "rogue", 5: "priest", 6: "deathknight",
              7: "shaman", 8: "mage", 9: "warlock", 11: "druid"}
# the client's character pane: left column, right column, weapons underneath
DOLL_LEFT = [0, 1, 2, 14, 4, 3, 18, 8]
DOLL_RIGHT = [9, 5, 6, 7, 10, 11, 12, 13]
DOLL_BOTTOM = [15, 16, 17]


def slot_html(e: dict) -> str:
    if e.get("empty"):
        return (f'<div class="dslot empty"><span class="dicon"></span>'
                f'<span class="dtext"><span class="slot">{esc(e["slot"])}</span><span class="dim">empty</span></span></div>')
    return (f'<div class="dslot"><img class="dicon q{e["quality"]}" src="{esc(e["icon"])}" alt="" loading="lazy">'
            f'<span class="dtext"><span class="slot">{esc(e["slot"])}</span>'
            f'<span class="item q{e["quality"]}">{esc(e["name"])}</span>'
            f'<span class="faint">item level {e["ilvl"]}</span>'
            + "".join(f'<span class="ench">{esc(n)}</span>' for n in e.get("enchants") or [])
            + "</span></div>")


def pvp_html(p: dict | None) -> str:
    """The PvP block of a character sheet: honor counters, arena teams, and
    the battleground record when the realm stores match statistics."""
    if not p:
        return '<p class="dim">No PvP data.</p>'
    tiles = [("Honorable kills", p["kills"]), ("Kills today", p["today"]),
             ("Kills yesterday", p["yesterday"]), ("Honor points", p["honor"]),
             ("Arena points", p["arena_points"])]
    html = '<div class="stats">' + "".join(
        f'<div class="stat"><span class="v">{fmt_stat(v)}</span><span class="k">{esc(k)}</span></div>'
        for k, v in tiles) + "</div>"
    if p["teams"]:
        rows = "".join(
            f'<tr><td>{esc(t["name"])}</td><td>{esc(t["bracket"])}</td>'
            f'<td class="num">{t["rating"]:,}</td><td class="num">{t["personal_rating"]:,}</td>'
            f'<td class="num">{t["season_wins"]} - {t["season_games"] - t["season_wins"]}</td>'
            f'<td class="num">{t["my_season_wins"]} - {t["my_season_games"] - t["my_season_wins"]}</td>'
            f'<td class="num">{t["week_wins"]} - {t["week_games"] - t["week_wins"]}</td></tr>'
            for t in p["teams"])
        html += ('<h3>Arena teams</h3><div class="tablewrap"><table class="list"><thead><tr>'
                 '<th>Team</th><th>Bracket</th><th>Team rating</th><th>Personal rating</th>'
                 '<th>Team season W - L</th><th>Own season W - L</th><th>Team week W - L</th>'
                 f'</tr></thead><tbody>{rows}</tbody></table></div>')
    sm = p["summary"]
    if not sm["played"]:
        html += ('<p class="dim">No battleground matches recorded. Each finished battleground is '
                 'stored with the character\'s killing blows, deaths, honorable kills, damage and '
                 'healing; arena matches and world PvP are counted in the honorable kills only.</p>')
        return html
    html += (f'<h3>Battlegrounds</h3><p class="dim">{sm["played"]:,} played, {sm["wins"]:,} won '
             f'({sm["win_pct"]}%). Totals: {sm["killing_blows"]:,} killing blows, {sm["deaths"]:,} deaths, '
             f'{sm["honorable_kills"]:,} honorable kills, {sm["damage"]:,} damage, {sm["healing"]:,} healing.</p>')
    rows = "".join(
        f'<tr><td class="dim">{esc(m["date"])}</td><td>{esc(m["name"])}</td><td>{esc(m["bracket"])}</td>'
        f'<td class="{"win" if m["win"] else "dim"}">{"Win" if m["win"] else "Loss"}</td>'
        f'<td class="num">{m["killing_blows"]:,}</td><td class="num">{m["deaths"]:,}</td>'
        f'<td class="num">{m["honorable_kills"]:,}</td><td class="num">{m["damage"]:,}</td>'
        f'<td class="num">{m["healing"]:,}</td></tr>' for m in p["recent"])
    html += ('<div class="tablewrap"><table class="list"><thead><tr><th>When</th><th>Battleground</th>'
             '<th>Levels</th><th>Result</th><th>Killing blows</th><th>Deaths</th><th>Honorable kills</th>'
             f'<th>Damage</th><th>Healing</th></tr></thead><tbody>{rows}</tbody></table></div>')
    if sm["played"] > len(p["recent"]):
        html += f'<p class="faint">The last {len(p["recent"])} matches of {sm["played"]:,}.</p>'
    return html


def character_page(r: dict, c: dict, session=None, model: bool = False) -> str:
    eq = c["equipment"]
    col = lambda idx: "".join(slot_html(eq[i]) for i in idx if i < len(eq))
    race_icon = f"https://wow.zamimg.com/images/wow/icons/large/race_{RACE_ICON.get(int(c['race']), 'human')}_{'female' if int(c['gender']) == 1 else 'male'}.jpg"
    class_icon = f"https://wow.zamimg.com/images/wow/icons/large/classicon_{CLASS_ICON.get(int(c['class']), 'warrior')}.jpg"
    stats = "".join(f'<div class="stat"><span class="v">{fmt_stat(v)}</span><span class="k">{esc(label)}</span></div>'
                    for label, v in c["stats"])
    guild = (" · &lt;" + esc(c["guild"]) + "&gt;") if c.get("guild") else ""
    stats_html = ('<div class="stats">' + stats + '</div>' if stats else
                  '<p class="dim">No saved stats yet - they are written every 15 minutes while the '
                  'character is online, and on logout.</p>')
    body = f"""<section class="card char">
<div class="char-head">
<img class="portrait" src="{race_icon}" alt="{esc(c["race_name"])}" title="{esc(c["race_name"])}">
<img class="portrait" src="{class_icon}" alt="{esc(c["class_name"])}" title="{esc(c["class_name"])}">
<div><h1>{esc(c["name"])}{' <span class="dot on" title="online"></span>' if c["online"] else ""}</h1>
<div class="dim">Level {c["level"]} {esc(c["race_name"])} <span class="cls c{c["class"]}">{esc(c["class_name"])}</span>
 · {esc(c["faction"])}{guild} · {esc(r["name"])} · {c["played_hours"]:,} hours played</div></div>
</div>
<div class="char-body">
{'<div><div id="model" class="model" data-src="/armory/' + esc(r["key"]) + '/' + esc(c["name"]) + '.glb">3D model needs JavaScript.</div><p class="faint">Drag to rotate, scroll to zoom. <span id="model-note"></span></p></div>' if model else ''}
<div><h2>Equipment</h2>
<div class="doll">
<div class="dcol">{col(DOLL_LEFT)}</div>
<div class="dcol">{col(DOLL_RIGHT)}</div>
<div class="drow">{col(DOLL_BOTTOM)}</div>
</div></div>
</div>
<h2>Stats</h2>
{stats_html}
<h2>PvP</h2>
{pvp_html(c.get("pvp"))}
<p class="faint"><a href="/armory/{esc(r["key"])}">Back to the {esc(r["name"])} armory</a></p>
</section>"""
    if model:
        body += ('<script src="/static/vendor/three.min.js"></script>'
                 '<script src="/static/vendor/GLTFLoader.js"></script>'
                 '<script src="/static/vendor/OrbitControls.js"></script>'
                 '<script src="/static/armory.js"></script>')
    return layout(f"{c['name']} - {r['name']}", body, session, wide=True)
