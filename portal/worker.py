"""
The one thread that changes game state.

HTTP handlers and acbuild only enqueue console_action rows. This
thread drains them - `account create`, `account set password`, `account set
2fa`, `ban account`, `unban account` through a running worldserver's console - and every few
minutes reconciles each game account against acore_auth, so a portal
deactivation that was lifted by hand comes back and one the admin cleared goes.

Two rules the whole design leans on:

* The console reply is not the source of truth. With ShowBanInWorld = 1 the
  ban text goes to players instead of the console, and acbuild's own commands
  can interleave in the same log. So after every command the worker re-reads
  acore_auth and believes only that; the reply text feeds error messages.
* A moderation ban is never touched. BanMgr::BanAccount would quietly set an
  existing temporary ban inactive and insert ours, and `unban account` would
  lift a ban a GM placed. So `account_banned` is checked *before* a command
  is issued, and such rows just wait (see game.decide).
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
from datetime import timedelta

import common
from portal import auth, db, game, mailer, store

CONSOLE_LOCK = threading.Lock()
MAX_ATTEMPTS = 5
CREATE_EXPIRY = timedelta(hours=24)
WAITING = "waiting for a worldserver"


def log(message: str) -> None:
    """stderr -> the journal. Never a password, token or secret."""
    print(f"[worker] {message}", file=sys.stderr, flush=True)


def short(exc: BaseException) -> str:
    return common.redact(f"{type(exc).__name__}: {str(exc)[:200]}", _masks())


def _masks() -> list[str]:
    return common.mask_values(common.load_secrets(), common.load_raw_config())


def _settings() -> dict:
    return common.portal_settings(common.load_raw_config())


def console(sp: dict, command: str, extra_masks=()) -> tuple[bool, list[str], str]:
    """One console command, serialised, followed by the settle pause the
    core needs to commit its asynchronous auth-database writes."""
    masks = _masks() + [m for m in extra_masks if m]
    with CONSOLE_LOCK:
        ok, lines, err = common.console_send(sp, command, masks, wait=8.0)
        time.sleep(0.5)
    return ok, lines, common.redact(err, masks)


def pick_world(worlds: list[dict] | None = None) -> dict | None:
    worlds = common.running_worlds() if worlds is None else worlds
    return worlds[0] if worlds else None


# --------------------------------------------------------------------------
# reconciliation
# --------------------------------------------------------------------------


def reconcile_one(row: dict, prefixes: list[str], worlds: list[dict] | None = None) -> dict:
    """Bring one game account in line with what the portal wants.

    Returns {"desired", "actual", "action", "ok", "error"}.
    """
    result = {"desired": None, "actual": None, "action": None, "ok": True, "error": None}
    if not row.get("acore_account_id") or common.is_bot_name(row["username"], prefixes):
        return result
    acore_id = int(row["acore_account_id"])
    gm = game.is_gm(acore_id)
    bans = game.effective_bans(acore_id)
    desired = game.desired_state(row, gm, prefixes)
    actual = game.actual_state(bans)
    action = game.decide(desired, actual)
    result.update(desired=desired, actual=actual, action=action)
    previous = row.get("enforcement_state")
    error = None

    if action:
        sp = pick_world(worlds)
        if not sp:
            error = WAITING
        else:
            settings = _settings()
            if action == "ban":
                command = game.cmd_ban(row["username"], game.marker_reason(settings["base_url"]))
            else:
                command = game.cmd_unban(row["username"])
            ok, lines, err = console(sp, command)
            bans = game.effective_bans(acore_id)
            actual = game.actual_state(bans)
            wanted = "marker_banned" if action == "ban" else "playable"
            if not ok:
                error = f"console: {err}"
            elif actual != wanted:
                error = game.message_for(game.classify(action, lines))
            result["actual"] = actual

    store.update_game_account(
        row["id"],
        enforcement_state=db.sql_str(actual),
        enforcement_checked_at=db.sql_dt(db.utcnow()),
        last_error=db.sql_str(error))
    result["ok"] = error is None
    result["error"] = error

    # a state that actually flipped for a player-owned, non-exempt account
    # gets a mail; a fresh creation (previous = unknown) does not
    if action and error is None and desired != "exempt" and row.get("portal_account_id"):
        flipped = (action == "ban" and previous == "playable") or \
                  (action == "unban" and previous == "marker_banned")
        if flipped:
            notify(row, action)
    return result


def notify(row: dict, action: str) -> None:
    account = store.portal_account_by_id(int(row["portal_account_id"]))
    if not account:
        return
    settings = _settings()
    if action == "ban":
        subject, body = mailer.deactivated_notice(row["username"], settings["base_url"])
    else:
        subject, body = mailer.reactivated_notice(row["username"])
    try:
        mailer.send(account["email"], subject, body)
    except mailer.MailError as exc:
        store.update_game_account(row["id"], last_error=db.sql_str(f"mail: {short(exc)}"))
        log(f"notice mail failed for {row['username']}: {short(exc)}")


def reconcile_all(worlds: list[dict] | None = None) -> int:
    if not store.enforcement_enabled():
        return 0
    cfg = common.load_config()
    prefixes = common.bot_prefixes(cfg, common.load_raw_config())
    n = 0
    for row in store.enforced_game_accounts():
        try:
            reconcile_one(row, prefixes, worlds)
            n += 1
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the rest
            store.update_game_account(row["id"], last_error=db.sql_str(short(exc)))
            log(f"reconcile {row['username']}: {short(exc)}")
    return n


def housekeeping() -> None:
    cutoff = db.sql_dt(db.utcnow() - CREATE_EXPIRY)
    now = db.sql_dt(db.utcnow())
    db.execute(f"UPDATE console_action SET status = 'expired', secret = NULL, "
               f"last_error = 'expired after 24 hours without a worldserver - request again', "
               f"finished_at = {now}, updated_at = {now} "
               f"WHERE kind = 'create' AND status IN ('pending', 'running') "
               f"AND created_at < {cutoff}")
    auth.housekeeping()


# --------------------------------------------------------------------------
# the queue
# --------------------------------------------------------------------------


def do_create(action: dict, sp: dict, prefixes: list[str]) -> None:
    row = store.game_account(int(action["game_account_id"]))
    if not row:
        store.finish_action(action["id"], "failed", "the game account row is gone")
        return
    attempts = int(action["attempts"]) + 1
    if attempts > MAX_ATTEMPTS:
        store.finish_action(action["id"], "failed", f"gave up after {MAX_ATTEMPTS} attempts")
        return
    store.update_action(action["id"], status="'running'", attempts=str(attempts))

    if row.get("acore_account_id"):
        store.finish_action(action["id"], "done")
        return
    existing = game.lookup_account(row["username"])
    if existing:
        store.finish_action(action["id"], "failed", game.message_for("exists"))
        store.update_game_account(row["id"], last_error=db.sql_str(game.message_for("exists")))
        return

    secret = action.get("secret") or ""
    if not secret:
        store.finish_action(action["id"], "failed", "the password is gone - request again")
        return
    command = game.cmd_create(row["username"], secret, action.get("email") or "")
    ok, lines, err = console(sp, command, [secret])
    if not ok:
        store.update_action(action["id"], status="'pending'",
                            last_error=db.sql_str(f"console: {err}"))
        return
    created = game.lookup_account(row["username"])
    if created:
        store.update_game_account(row["id"], acore_account_id=str(created["id"]),
                                  last_error="NULL")
        store.finish_action(action["id"], "done")
        row["acore_account_id"] = created["id"]
        row["enforcement_state"] = "unknown"
        reconcile_one(row, prefixes, [sp])
        log(f"created {row['username']} (acore id {created['id']})")
        return
    result = game.classify("create", lines)
    reply = "\n".join(lines)[:2000]
    if result in ("exists", "too_long"):
        store.finish_action(action["id"], "failed", game.message_for(result), reply)
        store.update_game_account(row["id"], last_error=db.sql_str(game.message_for(result)))
    else:
        store.finish_action(action["id"], "failed", game.message_for("unknown"), reply)
        store.update_game_account(row["id"], last_error=db.sql_str(game.message_for("unknown")))


def do_setpw(action: dict, sp: dict) -> None:
    row = store.game_account(int(action["game_account_id"]))
    secret = action.get("secret") or ""
    if not row or not row.get("acore_account_id"):
        store.finish_action(action["id"], "failed", "the game account does not exist yet")
        return
    if not secret:
        store.finish_action(action["id"], "failed", "the password is gone - request again")
        return
    store.update_action(action["id"], status="'running'",
                        attempts=str(int(action["attempts"]) + 1))
    ok, lines, err = console(sp, game.cmd_setpw(row["username"], secret), [secret])
    if not ok:
        store.finish_action(action["id"], "failed", f"console: {err}")
        return
    result = game.classify("setpw", lines)
    if result == "ok":
        store.finish_action(action["id"], "done")
    else:
        store.finish_action(action["id"], "failed", game.message_for(result),
                            "\n".join(lines)[:2000])


def do_2fa(action: dict, sp: dict) -> None:
    """Turn two-factor authentication on (kind 2fa_set, secret = base32) or
    off (kind 2fa_off). Success is read back from account.totp_secret, the
    console text only explains a failure."""
    row = store.game_account(int(action["game_account_id"]))
    if not row or not row.get("acore_account_id"):
        store.finish_action(action["id"], "failed", "the game account does not exist yet")
        return
    turning_on = action["kind"] == "2fa_set"
    secret = action.get("secret") or ""
    if turning_on and not secret:
        store.finish_action(action["id"], "failed", "the secret is gone - start again")
        return
    store.update_action(action["id"], status="'running'",
                        attempts=str(int(action["attempts"]) + 1))
    command = game.cmd_2fa_set(row["username"], secret) if turning_on else game.cmd_2fa_off(row["username"])
    ok, lines, err = console(sp, command, [secret])
    if not ok:
        store.finish_action(action["id"], "failed", f"console: {err}")
        return
    if game.has_2fa(int(row["acore_account_id"])) == turning_on:
        store.finish_action(action["id"], "done")
        log(f"2fa {'enabled' if turning_on else 'disabled'} for {row['username']}")
        return
    result = game.classify(action["kind"], lines)
    store.finish_action(action["id"], "failed",
                        game.message_for(result if result != "ok" else "unknown"),
                        "\n".join(lines)[:2000])


def do_reconcile(action: dict, worlds: list[dict], prefixes: list[str]) -> None:
    row = store.game_account(int(action["game_account_id"]))
    if not row:
        store.finish_action(action["id"], "failed", "the game account row is gone")
        return
    store.update_action(action["id"], status="'running'",
                        attempts=str(int(action["attempts"]) + 1))
    result = reconcile_one(row, prefixes, worlds)
    if result["error"] == WAITING:
        # nothing was sent; keep the row so the queue view shows it waiting
        store.update_action(action["id"], status="'pending'", last_error=db.sql_str(WAITING))
        return
    store.finish_action(action["id"], "done" if result["ok"] else "failed", result["error"])


def do_reset_email(action: dict) -> None:
    account = store.portal_account_by_id(int(action["portal_account_id"]))
    if not account:
        store.finish_action(action["id"], "failed", "no such portal account")
        return
    store.update_action(action["id"], status="'running'",
                        attempts=str(int(action["attempts"]) + 1))
    try:
        raw = auth.issue_token(account["id"], "reset")
        link = f"{_settings()['base_url'].rstrip('/')}/reset?token={raw}"
        mailer.send(account["email"], *mailer.reset_email(link))
        store.finish_action(action["id"], "done")
    except (mailer.MailError, db.Error) as exc:
        store.finish_action(action["id"], "failed", short(exc))


def process_pending() -> int:
    actions = store.pending_actions()
    if not actions:
        return 0
    worlds = common.running_worlds()
    prefixes = common.bot_prefixes(common.load_config(), common.load_raw_config())
    done = 0
    for action in actions:
        kind = action["kind"]
        try:
            if kind == "reset_email":
                do_reset_email(action)
            elif not worlds:
                if action.get("last_error") != WAITING:
                    store.update_action(action["id"], last_error=db.sql_str(WAITING))
                continue
            elif kind == "create":
                do_create(action, worlds[0], prefixes)
            elif kind == "setpw":
                do_setpw(action, worlds[0])
            elif kind in ("2fa_set", "2fa_off"):
                do_2fa(action, worlds[0])
            elif kind == "reconcile":
                do_reconcile(action, worlds, prefixes)
            else:
                store.finish_action(action["id"], "failed", f"unknown action kind {kind}")
            done += 1
        except Exception as exc:  # noqa: BLE001
            log(f"action {action['id']} ({kind}): {short(exc)}\n"
                + common.redact(traceback.format_exc()[-800:], _masks()))
            try:
                store.update_action(action["id"], status="'pending'",
                                    last_error=db.sql_str(short(exc)))
            except db.Error:
                pass
    return done


class Worker(threading.Thread):
    def __init__(self):
        super().__init__(name="portal-worker", daemon=True)
        self.stop = threading.Event()
        self.last_reconcile = 0.0
        self.last_request_seen = ""
        self.last_housekeeping = 0.0

    def run(self) -> None:
        log("started")
        while not self.stop.is_set():
            settings = _settings()
            try:
                self.tick(settings)
            except Exception as exc:  # noqa: BLE001 - the thread never dies
                log(f"tick: {short(exc)}")
            self.stop.wait(max(1, int(settings["queue_poll_seconds"])))

    def tick(self, settings: dict) -> None:
        process_pending()
        now = time.time()
        requested = db.setting("reconcile_requested_at") or ""
        due = now - self.last_reconcile >= int(settings["reconcile_seconds"])
        if due or requested > self.last_request_seen:
            self.last_reconcile = now
            self.last_request_seen = requested
            n = reconcile_all()
            if n:
                log(f"reconciled {n} account(s)")
        if now - self.last_housekeeping >= 600:
            self.last_housekeeping = now
            housekeeping()
