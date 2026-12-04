"""
Outgoing mail for the portal: verification links, reset links and the two
account-state notices, through the SMTP relay in instances.json (portal.smtp)
with the password from secrets.json (portal.smtp_password).

Plain text only. Nothing here logs a token, a link or a body - a mail log
line would be a second copy of a reset link.
"""

from __future__ import annotations

import base64
import smtplib
from email.message import EmailMessage

import common

TIMEOUT = 15


class MailError(Exception):
    pass


def settings() -> tuple[dict, str]:
    raw = common.load_raw_config()
    sec = common.load_secrets()
    smtp = common.portal_settings(raw)["smtp"]
    password = str((sec.get("portal") or {}).get("smtp_password") or "")
    return smtp, password


def send(to: str, subject: str, text: str, reply_to: str | None = None) -> None:
    smtp, password = settings()
    if not smtp["host"] or not smtp["from"]:
        raise MailError("mail is not configured (portal.smtp.host / from)")
    msg = EmailMessage()
    msg["From"] = smtp["from"]
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(text)
    tls = (smtp.get("tls") or "starttls").lower()
    try:
        if tls == "ssl":
            client = smtplib.SMTP_SSL(smtp["host"], int(smtp["port"]), timeout=TIMEOUT)
        else:
            client = smtplib.SMTP(smtp["host"], int(smtp["port"]), timeout=TIMEOUT)
        with client:
            client.ehlo()
            if tls == "starttls":
                client.starttls()
                client.ehlo()
            if smtp.get("user"):
                _login(client, smtp["user"], password)
            client.send_message(msg)
    except (smtplib.SMTPException, OSError) as exc:
        raise MailError(f"{type(exc).__name__}: {str(exc)[:160]}") from exc


def _login(client: smtplib.SMTP, user: str, password: str) -> None:
    """login(), but keep the server's refusal text.

    smtplib tries AUTH PLAIN, and when the relay answers with a 4xx/5xx and
    then hangs up (SendGrid does this for "Maximum credits exceeded"), the
    next mechanism it tries hits the closed socket and the useful reply is
    lost behind "Connection unexpectedly closed". So PLAIN is sent by hand
    first and its reply reported as is.
    """
    token = base64.b64encode(f"\0{user}\0{password}".encode()).decode()
    code, reply = client.docmd("AUTH PLAIN", token)
    if code == 235:
        return
    text = reply.decode(errors="replace") if isinstance(reply, bytes) else str(reply)
    if code == 334 or code == 504:
        # PLAIN not taken; let smtplib negotiate the rest
        client.login(user, password)
        return
    raise smtplib.SMTPAuthenticationError(code, f"relay refused the login: {code} {text}")


# --------------------------------------------------------------------------
# templates
# --------------------------------------------------------------------------


def _footer() -> str:
    support = common.portal_settings(common.load_raw_config())["support_email"]
    return f"\n\nQuestions? Write to {support}.\n" if support else "\n"


def verify_email(link: str) -> tuple[str, str]:
    return ("Confirm your email address",
            "Thanks for signing up.\n\nOpen this link to confirm your address:\n\n"
            f"{link}\n\nThe link works for 24 hours. If you did not sign up, ignore "
            "this mail." + _footer())


def reset_email(link: str) -> tuple[str, str]:
    return ("Reset your portal password",
            "Someone asked to reset the password of the portal account with this "
            f"address.\n\nOpen this link to choose a new password:\n\n{link}\n\nThe link "
            "works for one hour and once only. If that was not you, ignore this mail; "
            "your password is unchanged." + _footer())


def deactivated_notice(username: str, base_url: str) -> tuple[str, str]:
    return (f"Game account {username} is inactive",
            f"The game account {username} has been deactivated and cannot log in to "
            f"the game.\n\nIf you think that is a mistake, write to us at "
            f"{base_url}/contact." + _footer())


def reactivated_notice(username: str) -> tuple[str, str]:
    return (f"Game account {username} is active",
            f"The game account {username} is active and can log in to the game. No "
            "subscription or payment is needed.\n\nSee you in there." + _footer())
