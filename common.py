"""
What acbuild and the player portal share: config and secrets loading, the
mysql client wrapper, and the console command path.

Two processes read the same instances.json and secrets.json and talk to the
same worldservers, so the code that does it lives in one place. Everything
here is process-agnostic: no job state, no HTTP handler, no Popen handles.
acbuild keeps its SERVICE_HANDLES (the Popen objects of servers it started)
because services.status() falls back to the state file and /proc when it is
handed None, which is what the portal always does.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import dbdata
import realms
import services

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "instances.json"
SECRETS_PATH = APP_DIR / "secrets.json"
RUN_DIR = APP_DIR / "run"
ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


class ConfigError(Exception):
    pass


def load_config() -> dict:
    """Read instances.json fresh on every use so edits need no restart."""
    try:
        raw = json.loads(CONFIG_PATH.read_text())
    except FileNotFoundError:
        raise ConfigError(f"missing config file {CONFIG_PATH}")
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{CONFIG_PATH}: {exc}")

    defaults = raw.get("defaults", {})
    instances = {}
    for item in raw.get("instances", []):
        inst = dict(item)
        inst.setdefault("label", inst["id"])
        inst.setdefault("modules", [])
        inst["jobs"] = int(inst.get("jobs", defaults.get("jobs", os.cpu_count() or 8)))
        inst["cc"] = inst.get("cc", defaults.get("cc", "/usr/bin/clang"))
        inst["cxx"] = inst.get("cxx", defaults.get("cxx", "/usr/bin/clang++"))
        inst["cmake_args"] = list(inst.get("cmake_args", defaults.get("cmake_args", [])))
        inst["cmake_extra"] = list(inst.get("cmake_extra", []))
        validate_instance(inst)
        instances[inst["id"]] = inst
    if not instances:
        raise ConfigError("no instances defined")
    return {"defaults": defaults, "instances": instances}


def validate_instance(inst: dict) -> None:
    """Guard the paths before anything destructive can use them.

    Every installation keeps its build dir and install prefix inside its own
    source tree. Enforcing that here is what makes the 'wipe build directory'
    step safe: a typo in instances.json cannot point rm -rf at / or at another
    installation.
    """
    for key in ("id", "source", "build", "install"):
        if not inst.get(key):
            raise ConfigError(f"instance {inst.get('id', '?')}: missing '{key}'")
    src = Path(inst["source"])
    if not src.is_absolute():
        raise ConfigError(f"{inst['id']}: source must be an absolute path")
    for key in ("build", "install"):
        p = Path(inst[key])
        if not p.is_absolute():
            raise ConfigError(f"{inst['id']}: {key} must be an absolute path")
        if p == src or src not in p.parents:
            raise ConfigError(
                f"{inst['id']}: {key} ({p}) must live inside the source tree ({src})"
            )
        if len(p.parts) < 4:
            raise ConfigError(f"{inst['id']}: {key} ({p}) is suspiciously close to /")


def load_raw_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def child_env() -> dict:
    env = dict(os.environ)
    env.update(TERM="dumb", NO_COLOR="1", CLICOLOR="0", GIT_TERMINAL_PROMPT="0")
    env.pop("GIT_DIR", None)
    return env


# --------------------------------------------------------------------------
# secrets - kept out of instances.json so the registry stays shareable
# --------------------------------------------------------------------------


def load_secrets() -> dict:
    if not SECRETS_PATH.is_file():
        return {}
    try:
        return json.loads(SECRETS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def config_file_problems() -> list[str]:
    """Why instances.json or secrets.json would read as empty.

    load_secrets() and load_raw_config() return {} on a parse error so the
    panel keeps running; the cost is that a stray trailing comma looks exactly
    like "the key is not set". Anything that tells a human a key is missing
    should print this first.
    """
    out = []
    for path in (CONFIG_PATH, SECRETS_PATH):
        if not path.is_file():
            continue
        try:
            json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            out.append(f"{path.name} is not valid JSON: {exc.msg} (line {exc.lineno}, "
                       f"column {exc.colno}) - a trailing comma or a missing quote, usually")
        except OSError as exc:
            out.append(f"{path.name} cannot be read: {exc}")
    return out


def save_secrets(data: dict) -> None:
    SECRETS_PATH.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(SECRETS_PATH, 0o600)


def mask_values(sec: dict, raw: dict | None = None) -> list[str]:
    """Every secret string that must never appear in output.

    Built once per operation and passed around: redact() is called per log
    line, so it cannot be re-reading config files to find out what to hide.
    """
    values = [sec.get("db_password"), sec.get("admin_password"), sec.get("totp_master_secret")]
    values += list((sec.get("db_passwords") or {}).values())
    values += [pw for bucket in (sec.get("instances") or {}).values()
               for pw in (bucket or {}).values()]
    # the portal's own secrets: the PayPal client secret (donations) and the SMTP password
    values += [v for v in (sec.get("portal") or {}).values() if isinstance(v, str)]
    # a config written before this was disallowed may still hold one; mask it
    # rather than leak it, even though saving such a config is now refused
    for inst in (raw or {}).get("instances", []) or []:
        overrides = ((inst.get("realm") or {}).get("db_passwords") or {})
        values += list(overrides.values())
    return [v for v in dict.fromkeys(values) if v]


def redact(text, masks) -> str:
    """Never let a database password reach an API response or a job log."""
    out = str(text)
    for value in masks:
        out = out.replace(value, "•" * 8)
    return out


# --------------------------------------------------------------------------
# mysql
# --------------------------------------------------------------------------


def mysql_available() -> bool:
    return shutil.which("mysql") is not None


def mysql_creds(auth: dict, sec: dict, admin: bool = False) -> dict | None:
    """Credentials for talking to MySQL, or None when we have no password.

    admin=True asks for the account that may CREATE DATABASE and GRANT; it
    falls back to the runtime account, which is enough once the databases and
    grants already exist.
    """
    if admin and sec.get("admin_password"):
        return {"host": auth["host"], "port": auth["port"],
                "user": sec.get("admin_user") or "root",
                "password": sec["admin_password"]}
    # the login pool owns the shared auth database, which is what the realm
    # rows and the flag reset are written to
    user = realms.pool_user(auth, "login")
    password = realms.pool_password(sec, "login")
    if user and password:
        return {"host": auth["host"], "port": auth["port"],
                "user": user, "password": password}
    return None


def _cnf_value(value) -> str:
    """Quote a value for a MySQL option file.

    One implementation, in dbdata, because getting this wrong is expensive: an
    unquoted value runs to end of line and `#` starts a comment, so a password
    containing `#` is truncated and every connection fails with a misleading
    access-denied.
    """
    return dbdata.cnf_value(value)


def mysql_exec(sql: str, creds: dict, database: str = "", timeout: int = 120,
               raw: bool = True):
    """Run SQL through the mysql client.

    The password goes into a 0600 defaults file rather than argv, so it never
    shows up in the process list of a shared machine.

    `raw=False` drops `--raw`, so the client escapes tabs, newlines,
    backslashes and NUL inside values (`\\t`, `\\n`, `\\\\`, `\\0`) and a
    tab-separated row can be split safely. acbuild keeps the default because
    it only ever parses ids, names and timestamps; the portal reads free text.
    """
    if not mysql_available():
        return 127, "", "the mysql client is not installed"
    fd_dir = Path(tempfile.mkdtemp(prefix="acbuild-my-"))
    try:
        cnf = fd_dir / "my.cnf"
        cnf.write_text(
            "[client]\n"
            f"host={_cnf_value(creds['host'])}\n"
            f"port={int(creds['port'])}\n"
            f"user={_cnf_value(creds['user'])}\n"
            f"password={_cnf_value(creds['password'])}\n"
        )
        os.chmod(cnf, 0o600)
        argv = ["mysql", f"--defaults-extra-file={cnf}", "--batch"]
        if raw:
            argv.append("--raw")
        if database:
            argv.append(database)
        try:
            proc = subprocess.run(argv, input=sql, capture_output=True, text=True,
                                  timeout=timeout, env=child_env())
            # strip the trailing newline but keep tabs: in --batch output an
            # empty string in the last column of the last row is a bare tab
            return proc.returncode, proc.stdout.strip(" \r\n"), proc.stderr.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, "", str(exc)
    finally:
        shutil.rmtree(fd_dir, ignore_errors=True)


# --------------------------------------------------------------------------
# the servers
# --------------------------------------------------------------------------


def auth_service_spec() -> dict | None:
    """The one authserver, on whichever install owns it."""
    try:
        cfg = load_config()
    except ConfigError:
        return None
    raw = load_raw_config()
    auth = realms.auth_settings(raw)
    owner = auth["owner"] or (next(iter(cfg["instances"]), None))
    inst = cfg["instances"].get(owner)
    if not inst:
        return None
    conf = Path(inst["install"]) / "etc" / "authserver.conf"
    port = realms.read_conf(conf, ["RealmServerPort"]).get("RealmServerPort")
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = services.SERVER_KINDS["auth"]["default_port"]
    return services.spec(inst, "auth", RUN_DIR, port, grace=inst.get("stop_grace"))


def world_service_specs() -> list[dict]:
    """One worldserver per installation."""
    try:
        cfg = load_config()
    except ConfigError:
        return []
    raw = load_raw_config()
    out = []
    for index, inst in enumerate(cfg["instances"].values()):
        conf = Path(inst["install"]) / "etc" / "worldserver.conf"
        # the installed config is the truth about which port it will bind;
        # fall back to the intended realm layout when it is not written yet
        port = realms.read_conf(conf, ["WorldServerPort"]).get("WorldServerPort")
        if not port:
            port = realms.realm_settings(
                inst, index, raw.get("realm_address") or "127.0.0.1")["port"]
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = services.SERVER_KINDS["world"]["default_port"]
        out.append(services.spec(inst, "world", RUN_DIR, port,
                                 grace=inst.get("stop_grace")))
    return out


def service_specs() -> list[dict]:
    sp = auth_service_spec()
    return ([sp] if sp else []) + world_service_specs()


def running_worlds() -> list[dict]:
    """Every worldserver that is up right now, in config order.

    Game accounts and bans live in the auth database every realm shares, so
    `account create` and `ban account` may go to any running worldserver - the
    portal has no reason to prefer one. Status is read without a Popen handle:
    services.status() falls back to the state file and /proc, which is how a
    second process (or a restarted panel) sees servers it did not start.
    """
    out = []
    for sp in world_service_specs():
        st = services.status(sp, None, read_conf=realms.read_conf)
        if st["state"] == "running":
            out.append(sp)
    return out


# Console commands whose trailing arguments are secret. The CLI echoes what
# it reads to stdout, which acbuild captures, so anything typed at the
# console otherwise lands in the log in clear - whether it was typed here or
# by someone at the real terminal.
SECRET_COMMANDS = [
    re.compile(rb"(account\s+create\s+\S+\s+)([^\r\n]+)", re.I),
    re.compile(rb"(account\s+set\s+password\s+\S+\s+)([^\r\n]+)", re.I),
    re.compile(rb"(account\s+password\s+)([^\r\n]+)", re.I),
    re.compile(rb"(account\s+set\s+2fa\s+\S+\s+)([^\r\n]+)", re.I),
    re.compile(rb"(bnetaccount\s+create\s+\S+\s+)([^\r\n]+)", re.I),
]


# How far each console log has already been scrubbed: path -> (inode, offset).
# Rescanning from the start on every call meant running the patterns over the
# whole file (tens of megabytes on a long-lived server) each time the console
# view polled, which kept the panel's interpreter busy and every other request
# waiting behind it.
_SCRUBBED: dict[str, tuple[int, int]] = {}
_SCRUB_LOCK = threading.Lock()
# Rescan this much before the previous end, so a command line that was only
# half written last time is seen whole.
_SCRUB_OVERLAP = 8192


def scrub_console(path: Path) -> int:
    """Blank secrets out of a console log, in place.

    The replacement is the same length as what it overwrites and is written
    at a fixed offset, so the server appending to the file at the same time
    is unaffected. Matching the command line rather than the password itself
    means a short password cannot match innocent text elsewhere.

    Only what was appended since the last call is scanned. A file that was
    replaced or truncated is scanned again from the start.
    """
    key = str(path)
    with _SCRUB_LOCK:
        try:
            st = path.stat()
        except OSError:
            return 0
        if not stat.S_ISREG(st.st_mode):
            return 0
        inode, done = _SCRUBBED.get(key, (None, 0))
        if inode != st.st_ino or st.st_size < done:
            done = 0
        if st.st_size == done:
            return 0
        start = max(0, done - _SCRUB_OVERLAP)
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                data = fh.read()
        except OSError:
            return 0
        # begin at a line boundary so a pattern cannot match from mid-line
        skip = 0
        if start:
            nl = data.find(b"\n")
            skip = len(data) if nl < 0 else nl + 1
        spans = []
        for pattern in SECRET_COMMANDS:
            for m in pattern.finditer(data, skip):
                if set(m.group(2)) - {ord("*")}:      # not already scrubbed
                    spans.append((start + m.start(2), len(m.group(2))))
        if spans:
            try:
                with open(path, "r+b") as fh:
                    for offset, length in spans:
                        fh.seek(offset)
                        fh.write(b"*" * length)
            except OSError:
                return 0
        _SCRUBBED[key] = (st.st_ino, start + len(data))
        return len(spans)


def mask_secret_line(line: str) -> str:
    """Same masking for what we hand back to the browser."""
    out = line
    for pattern in SECRET_COMMANDS:
        m = pattern.search(out.encode())
        if m:
            out = (out[:m.start(2)] + "*" * len(m.group(2)) + out[m.end(2):])
    return out


def console_send(sp: dict, command: str, masks, wait: float = 6.0):
    """Send one console command to a running server and return what it printed.

    Everything the panel does to game state goes through the server's own
    command handler, so it obeys the same validation, permissions and logging as
    typing the command at the terminal.
    """
    console = Path(sp["console"])
    before = console.stat().st_size if console.is_file() else 0
    ok, message = services.send_command(sp, command)
    if not ok:
        return False, [], message

    deadline = time.time() + wait
    text = ""
    while time.time() < deadline:
        time.sleep(0.35)
        try:
            with open(console, "r", errors="replace") as fh:
                fh.seek(before)
                text = fh.read()
        except OSError:
            text = ""
        if text.strip():
            time.sleep(0.35)
            try:
                with open(console, "r", errors="replace") as fh:
                    fh.seek(before)
                    text = fh.read()
            except OSError:
                pass
            break

    scrub_console(console)
    lines = [services.ANSI_RE.sub("", l).rstrip()
             for l in text.splitlines() if l.strip()]
    lines = [mask_secret_line(l) for l in lines]
    return True, [redact(l, masks) for l in lines], ""


# --------------------------------------------------------------------------
# player portal settings
# --------------------------------------------------------------------------

PORTAL_DEFAULTS = {
    "host": "0.0.0.0",
    "port": 8771,
    "base_url": "",
    "trusted_proxies": [],
    "paypal_env": "sandbox",
    "paypal_client_id": "",          # donations only; game accounts are free
    "session_days": 14,
    "reconcile_seconds": 300,
    "queue_poll_seconds": 3,
    "smtp": {"host": "", "port": 587, "tls": "starttls", "user": "", "from": ""},
    "exempt_prefixes": [],
    "support_email": "",
    # shown on the public pages (README: "Public pages")
    "business_name": "",
    "contact_email": "",
    # the address players put in realmlist.wtf; empty = the first realm's public address
    "realmlist_host": "",
    # a 3.3.5a client (folder holding Data/*.MPQ) for the armory's 3D models and icons
    "client_root": "",
}


def portal_settings(raw: dict) -> dict:
    """The non-secret portal settings from instances.json, defaults filled."""
    given = dict((raw or {}).get("portal") or {})
    out = {}
    for key, default in PORTAL_DEFAULTS.items():
        if key == "smtp":
            smtp = dict(default)
            smtp.update({k: v for k, v in (given.get("smtp") or {}).items()
                         if k in default})
            out["smtp"] = smtp
        elif isinstance(default, list):
            out[key] = [str(v) for v in (given.get(key) or [])]
        elif isinstance(default, int):
            try:
                out[key] = int(given.get(key, default))
            except (TypeError, ValueError):
                out[key] = default
        else:
            out[key] = str(given.get(key) or default)
    return out


def portal_db(raw: dict, sec: dict) -> dict | None:
    """Credentials for the portal's own database, or None when incomplete.

    The user lives under auth.portal in instances.json next to the other pool
    accounts; the password under db_passwords.portal in secrets.json, like
    theirs.
    """
    auth = realms.auth_settings(raw or {})
    portal = auth.get("portal") or {}
    user = str(portal.get("user") or "")
    password = str(((sec or {}).get("db_passwords") or {}).get("portal") or "")
    if not user or not password:
        return None
    return {"host": auth["host"], "port": auth["port"], "user": user,
            "password": password, "database": str(portal.get("db") or "acore_site")}


def bot_prefixes(cfg: dict, raw: dict) -> list[str]:
    """Account-name prefixes that mark playerbot accounts, upper-cased.

    mod-playerbots creates its random bot accounts as
    `<AiPlayerbot.RandomBotAccountPrefix><number>` (RandomPlayerbotFactory.cpp
    builds the name with `prefix << number`), default `rndbot`
    (PlayerbotAIConfig.cpp). Each install with the module may set its own
    prefix, so every install's playerbots.conf is read. `portal.exempt_prefixes`
    lets the owner add prefixes for bots made by other means.
    """
    found = []
    for inst in (cfg or {}).get("instances", {}).values():
        has_module = any((m or {}).get("name") == "mod-playerbots"
                         for m in inst.get("modules") or [])
        if not has_module:
            continue
        conf = Path(inst["install"]) / "etc" / "modules" / "playerbots.conf"
        value = realms.read_conf(conf, ["AiPlayerbot.RandomBotAccountPrefix"]).get(
            "AiPlayerbot.RandomBotAccountPrefix")
        found.append(value or "rndbot")
    found += portal_settings(raw)["exempt_prefixes"]
    return list(dict.fromkeys(p.upper() for p in found if p))


def is_bot_name(username: str, prefixes) -> bool:
    name = (username or "").upper()
    return any(re.fullmatch(re.escape(prefix) + r"[0-9]+", name) for prefix in prefixes)
