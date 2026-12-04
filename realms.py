"""
Realm layout for acbuild: turn the instance registry into the config changes
that let every worldserver run at once behind one authserver.

What this encodes (all verified against the source tree, not folklore):

* ``Updates.EnableDatabases`` is a bitmask - 1 auth, 2 characters, 4 world
  (``DatabaseLoader.h``). Exactly one process may own the shared auth DB, so
  every worldserver gets 6 and only the authserver keeps 1. dbimport ships as 7
  and stays 7 on the install that owns auth, 6 everywhere else.
* ``RealmID`` must match the ``realmlist.id`` the client picked, because the
  worldserver looks itself up with ``WHERE id = {}`` (``worldserver/Main.cpp``)
  and drops sessions on a mismatch.
* The realmlist row must exist *before* first start: ``LoadRealmInfo()``
  returns bool but its call site ignores it, so a missing row boots a server
  with an empty realm name and unresolved addresses instead of failing.
* ``DataDir`` defaults to ``"."`` - relative to the process working directory -
  and cannot be changed by a config reload, so it is always written absolute.
* The realm list query is ``WHERE flag <> 3``. A worldserver that dies during
  startup leaves flag 1, the authserver ORs in 2 on its own boot, and the realm
  becomes invisible at flag 3. ``reset_flags_sql`` is the documented fix.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

# Keys whose values are quoted in the shipped .conf.dist files.
QUOTED_KEYS = {
    "LoginDatabaseInfo", "WorldDatabaseInfo", "CharacterDatabaseInfo",
    "DataDir", "LogsDir", "PidFile", "BindIP",
}

# Updates.EnableDatabases bits, from DatabaseLoader.h
DB_LOGIN, DB_CHARACTERS, DB_WORLD = 1, 2, 4
WORLDSERVER_MASK = DB_CHARACTERS | DB_WORLD      # 6 - auth deliberately cleared
AUTHSERVER_MASK = DB_LOGIN                        # 1 - sole owner of acore_auth
DBIMPORT_MASK_ALL = DB_LOGIN | DB_CHARACTERS | DB_WORLD   # 7

GAMEBUILD = 12340


# --------------------------------------------------------------------------
# conf file reading and surgical writing
# --------------------------------------------------------------------------


def _key_re(key: str) -> re.Pattern:
    return re.compile(r"^(\s*)(" + re.escape(key) + r")(\s*)=(\s*)(.*?)(\s*)$")


def _commented_key_re(key: str) -> re.Pattern:
    return re.compile(r"^\s*#\s*" + re.escape(key) + r"\s*=")


def read_conf(path: Path, keys) -> dict:
    """Current value of each key, unquoted. Missing keys are simply absent."""
    out = {}
    if not path.is_file():
        return out
    lines = path.read_text(errors="replace").splitlines()
    pats = {k: _key_re(k) for k in keys}
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        for key, pat in pats.items():
            if key in out:
                continue
            m = pat.match(line)
            if m:
                out[key] = m.group(5).strip().strip('"')
    return out


def format_value(key: str, value) -> str:
    v = str(value)
    # A module's connection key is quoted the same way the core's three are;
    # matching on the suffix covers pools acbuild has never heard of.
    quoted = key in QUOTED_KEYS or key.endswith("DatabaseInfo")
    return f'"{v}"' if quoted else v


def plan_conf(path: Path, desired: dict) -> list[dict]:
    """What writing `desired` into `path` would change. Reads only.

    Each entry: {key, old, new, action}. action is one of
    same / update / uncomment (an existing commented-out line) / append.
    """
    changes = []
    exists = path.is_file()
    lines = path.read_text(errors="replace").splitlines() if exists else []
    for key, value in desired.items():
        new = format_value(key, value)
        pat, cpat = _key_re(key), _commented_key_re(key)
        found = None
        commented = None
        for i, line in enumerate(lines):
            if line.lstrip().startswith("#"):
                if commented is None and cpat.match(line):
                    commented = i
                continue
            m = pat.match(line)
            if m and found is None:
                found = (i, m.group(5).strip())
        if found is not None:
            old = found[1]
            changes.append({
                "key": key, "old": old, "new": new,
                "action": "same" if old == new else "update",
            })
        elif commented is not None:
            changes.append({"key": key, "old": None, "new": new, "action": "uncomment"})
        else:
            changes.append({"key": key, "old": None, "new": new,
                            "action": "missing" if not exists else "append"})
    return changes


def apply_conf(path: Path, desired: dict, backup_dir: Path) -> tuple[list[dict], Path | None]:
    """Write `desired` into `path`, keeping every other line byte-identical.

    Returns (changes, backup_path). Only touched when something actually
    differs, so re-applying an unchanged layout writes nothing at all.
    """
    if not path.is_file():
        raise FileNotFoundError(path)

    changes = plan_conf(path, desired)
    if not any(c["action"] != "same" for c in changes):
        return changes, None

    # newline="" keeps the file's real line endings visible; read_text() would
    # translate CRLF to LF and we would silently rewrite the file as LF
    with open(path, "r", errors="replace", newline="") as fh:
        original = fh.read()
    newline = "\r\n" if "\r\n" in original else "\n"
    lines = original.splitlines()

    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak"
    shutil.copy2(path, backup)

    appended = []
    for change in changes:
        if change["action"] == "same":
            continue
        key, new = change["key"], change["new"]
        pat, cpat = _key_re(key), _commented_key_re(key)
        done = False
        for i, line in enumerate(lines):
            if line.lstrip().startswith("#"):
                continue
            m = pat.match(line)
            if m:
                # keep the file's own indentation and = alignment
                lines[i] = f"{m.group(1)}{m.group(2)}{m.group(3)}={m.group(4) or ' '}{new}"
                done = True
                break
        if done:
            continue
        for i, line in enumerate(lines):
            if cpat.match(line):
                lines.insert(i + 1, f"{key} = {new}")
                done = True
                break
        if not done:
            appended.append(f"{key} = {new}")

    if appended:
        lines += ["", "# ---- added by acbuild ----"] + appended

    tmp = path.with_name(path.name + ".acbuild.tmp")
    with open(tmp, "w", newline="") as fh:
        fh.write(newline.join(lines) + newline)
    tmp.replace(path)
    return changes, backup


# --------------------------------------------------------------------------
# realm settings
# --------------------------------------------------------------------------


def sanitise(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", text or "").strip("_").lower()


POOLS = ("login", "world", "characters")

# Which *DatabaseInfo key each pool writes, and which Updates bit owns it.
POOL_CONF_KEY = {
    "login": "LoginDatabaseInfo",
    "world": "WorldDatabaseInfo",
    "characters": "CharacterDatabaseInfo",
}


def auth_settings(cfg_raw: dict) -> dict:
    """Connection settings, with a credential set per database pool.

    The three pools get their own user because they are not equivalent: the
    login pool talks to the one database every realm shares, while world and
    characters are per realm. Giving them separate accounts means a realm's
    worldserver can be granted its own two databases and nothing else.

    An older config with a single `auth.user` still works - that user becomes
    the default for all three pools.
    """
    a = dict(cfg_raw.get("auth") or {})
    a.setdefault("owner", "")
    a.setdefault("host", "127.0.0.1")
    a.setdefault("port", 3306)
    a.setdefault("user", "acore")            # legacy single-account setting
    a.setdefault("auth_db", "acore_auth")
    a.setdefault("realms_state_update_delay", 20)

    pools = dict(a.get("pools") or {})
    for pool in POOLS:
        entry = dict(pools.get(pool) or {})
        entry.setdefault("user", a["user"])
        pools[pool] = entry
    # a module's pool inherits the characters account unless told otherwise:
    # it holds mutable per-realm state, same as characters does
    for pool, entry in list(pools.items()):
        if pool not in POOLS:
            entry = dict(entry or {})
            entry.setdefault("user", pools["characters"]["user"])
            pools[pool] = entry
    a["pools"] = pools
    # the player portal's own database and account; an empty user means
    # "no portal" and every generator below leaves it out
    portal = dict(a.get("portal") or {})
    portal.setdefault("db", "acore_site")
    portal.setdefault("user", "")
    a["portal"] = portal
    return a


def portal_grant(auth: dict, secrets: dict) -> tuple | None:
    """(user, password, database) for the portal, or None when not configured."""
    user = str((auth.get("portal") or {}).get("user") or "")
    password = str(((secrets or {}).get("db_passwords") or {}).get("portal") or "")
    if not user or not password:
        return None
    return (user, password, str(auth["portal"].get("db") or "acore_site"))


# The core's three pools, keyed by the enum name in DatabaseLoader.h.
CORE_BITS = {"login": "login", "character": "characters", "world": "world"}


def updater_bits(inst: dict) -> dict:
    """The DATABASE_* bitmask, read from this install's own source.

    Forks add pools: mod-playerbots' core defines DATABASE_PLAYERBOTS = 8 and a
    fourth connection. Reading the enum out of the tree being built means the
    mask stays right without acbuild knowing which fork it is looking at - and
    writing 6 on such a build silently stops that database being created.
    """
    header = (Path(inst["source"]) / "src/server/database/Database"
              / "DatabaseLoader.h")
    bits: dict[str, int] = {}
    try:
        text = header.read_text(errors="replace")
    except OSError:
        text = ""
    for name, value in re.findall(r"DATABASE_([A-Z]+)\s*=\s*(\d+)", text):
        key = name.lower()
        if key == "mask":
            continue
        bits[CORE_BITS.get(key, key)] = int(value)
    if not bits:
        bits = {"login": DB_LOGIN, "characters": DB_CHARACTERS, "world": DB_WORLD}
    return bits


def updater_masks(inst: dict) -> dict:
    """What Updates.EnableDatabases should be for each process."""
    bits = updater_bits(inst)
    login = bits.get("login", DB_LOGIN)
    everything = 0
    for value in set(bits.values()):
        everything |= value
    return {"bits": bits, "all": everything, "login": login,
            # a worldserver owns everything except the shared auth database
            "world": everything & ~login}


DB_INFO_KEY_RE = re.compile(r"^([A-Za-z]\w*)DatabaseInfo\s*=", re.M)


def find_db_conf_keys(inst: dict) -> dict:
    """{pool: (conf file relative to etc/, option name)} across an install.

    Discovered rather than assumed, because a module's connection is configured
    in the module's own file - PlayerbotsDatabaseInfo lives in
    modules/playerbots.conf, not worldserver.conf.
    """
    etc = Path(inst["install"]) / "etc"
    seen: dict[str, list] = {}
    if not etc.is_dir():
        return {}
    for conf in sorted(etc.glob("**/*.conf")):
        try:
            text = conf.read_text(errors="replace")
        except OSError:
            continue
        rel = str(conf.relative_to(etc))
        for name in DB_INFO_KEY_RE.findall(text):
            pool = "characters" if name == "Character" else name.lower()
            seen.setdefault(pool, []).append((rel, name + "DatabaseInfo"))

    def rank(location):
        rel = location[0]
        # A module reads its connection from its own file. dbimport.conf also
        # holds a copy - acbuild writes one there so the importer can open the
        # pool - and picking that copy as the source of truth would quietly
        # stop managing the module's real file, since it sorts first.
        if rel.startswith("modules/"):
            return 0
        if rel == "dbimport.conf":
            return 3
        if rel in ("worldserver.conf", "authserver.conf"):
            return 1
        return 2

    return {pool: sorted(locations, key=rank)[0] for pool, locations in seen.items()}


def extra_pools(inst: dict, realm: dict) -> list[dict]:
    """Database pools beyond the core three that this install actually has."""
    bits = updater_bits(inst)
    keys = find_db_conf_keys(inst)
    out = []
    for pool, bit in sorted(bits.items(), key=lambda kv: kv[1]):
        if pool in ("login", "characters", "world"):
            continue
        location = keys.get(pool)
        if not location:
            continue
        override = (realm.get("extra_dbs") or {}).get(pool)
        out.append({
            "key": pool,
            "bit": bit,
            "file": location[0],
            "conf_key": location[1],
            "db": override or f"acore_{pool}_{sanitise(inst['id'])}",
        })
    return out


def pool_user(auth: dict, pool: str, inst: dict | None = None) -> str:
    """The account for one pool, honouring a per-install override.

    Usernames are not secret, so they live in instances.json alongside
    everything else. Passwords never do - see pool_password.
    """
    if inst:
        override = ((inst.get("realm") or {}).get("db_users") or {}).get(pool)
        if override:
            return str(override)
    entry = auth["pools"].get(pool)
    if entry and entry.get("user"):
        return str(entry["user"])
    if pool != "characters":
        # a module pool inherits the *resolved* characters account for this
        # install, per-install override included - inheriting the pool default
        # instead would hand two installs the same user with two passwords
        return pool_user(auth, "characters", inst)
    return str(auth["pools"]["characters"]["user"])


def pool_password(secrets: dict, pool: str, instance_id: str = "") -> str:
    """The password for one pool, read only from the secrets file.

    Order: an override for this installation, then the pool's own password,
    then the single legacy password. instances.json is world readable and meant
    to be shareable, so it is never consulted for a password - that is the
    whole reason secrets.json exists.
    """
    if instance_id:
        per_instance = (secrets.get("instances") or {}).get(instance_id) or {}
        if per_instance.get(pool):
            return str(per_instance[pool])
    per_pool = secrets.get("db_passwords") or {}
    if pool not in POOLS:
        # matches pool_user's fallback: the characters account for this install
        return str(((secrets.get("instances") or {}).get(instance_id) or {}).get(pool)
                   or per_pool.get(pool)
                   or ((secrets.get("instances") or {}).get(instance_id) or {}).get("characters")
                   or per_pool.get("characters")
                   or secrets.get("db_password") or "")
    return str(per_pool.get(pool) or secrets.get("db_password") or "")


def resolve_creds(auth: dict, secrets: dict, inst: dict | None = None,
                  extra: list[dict] | None = None) -> dict:
    """{pool: (user, password)} for one installation, module pools included."""
    instance_id = (inst or {}).get("id", "")
    pools = list(POOLS) + [p["key"] for p in (extra or [])]
    return {pool: (pool_user(auth, pool, inst), pool_password(secrets, pool, instance_id))
            for pool in pools}


def realm_settings(inst: dict, index: int, address: str = "127.0.0.1") -> dict:
    """An instance's realm block, with defaults filled in.

    Defaults are derived from the instance's position so a fresh registry is
    already collision free: realm ids 1.., ports 8085.., and per-realm database
    names. The first install keeps the plain acore_world / acore_characters
    names it was almost certainly already using.
    """
    r = dict(inst.get("realm") or {})

    r.setdefault("id", index + 1)
    r.setdefault("name", inst.get("label") or inst["id"])
    r.setdefault("port", 8085 + index)
    r.setdefault("address", address)
    r.setdefault("local_address", address)
    r.setdefault("subnet_mask", "255.255.255.0")
    # Database names are derived from the install id, never its position. An
    # index-based default renames a realm's databases the moment another
    # install is removed or reordered, which silently points a worldserver at
    # an empty database instead of its own.
    for key, value in auto_db_names(inst["id"]).items():
        r.setdefault(key, value)
    r.setdefault("data_dir", str(Path(inst["install"]) / "data"))
    r.setdefault("soap_port", 7878 + index)
    r.setdefault("ra_port", 3443 + index)
    r.setdefault("gamebuild", GAMEBUILD)
    r.setdefault("enabled", True)
    return r


def auto_db_names(instance_id: str) -> dict:
    suffix = sanitise(instance_id)
    return {"world_db": f"acore_world_{suffix}",
            "characters_db": f"acore_characters_{suffix}"}


def autoname_plan(entries: list[dict]) -> list[dict]:
    """Collision-free database names for every realm, and what would change.

    Names come from the install id, so they are stable and obvious. A second
    pass appends a counter in the unlikely case two ids sanitise to the same
    string.
    """
    taken: set[str] = set()
    plan = []
    for entry in entries:
        wanted = auto_db_names(entry["id"])
        for key in ("world_db", "characters_db"):
            name = wanted[key]
            n = 2
            while name in taken:
                name = f"{wanted[key]}_{n}"
                n += 1
            taken.add(name)
            wanted[key] = name
        current = {k: entry["realm"].get(k) for k in ("world_db", "characters_db")}
        plan.append({
            "id": entry["id"],
            "current": current,
            "proposed": wanted,
            "changes": {k: v for k, v in wanted.items() if current.get(k) != v},
        })
    return plan


def db_info(host, port, user, password, database) -> str:
    return f"{host};{port};{user};{password};{database}"


def _pool_info(auth, creds, pool, database) -> str:
    user, password = creds[pool]
    return db_info(auth["host"], auth["port"], user, password, database)


def db_lines(auth, realm, creds) -> dict:
    """The three *DatabaseInfo lines, each with its own pool's account."""
    return {
        "LoginDatabaseInfo": _pool_info(auth, creds, "login", auth["auth_db"]),
        "WorldDatabaseInfo": _pool_info(auth, creds, "world", realm["world_db"]),
        "CharacterDatabaseInfo": _pool_info(auth, creds, "characters",
                                            realm["characters_db"]),
    }


def desired_worldserver(inst, realm, auth, creds, totp_secret: str = "") -> dict:
    install = Path(inst["install"])
    return {
        "RealmID": realm["id"],
        "WorldServerPort": realm["port"],
        **db_lines(auth, realm, creds),
        "DataDir": realm["data_dir"],
        "LogsDir": str(install / "logs"),
        "PidFile": str(install / "logs" / "worldserver.pid"),
        "Updates.EnableDatabases": updater_masks(inst)["world"],
        "SOAP.Port": realm["soap_port"],
        "Ra.Port": realm["ra_port"],
        **totp_line(totp_secret),
    }


def totp_line(totp_secret: str) -> dict:
    """`secrets.json: totp_master_secret` as the servers' TOTPMasterSecret.

    The authserver decrypts every stored 2FA secret with it, the worldserver
    encrypts new ones (`account set 2fa`), so every install gets the same
    value. Left out when unset: the core then stores secrets in the clear,
    and the portal's 2FA page says it is not available.
    """
    return {"TOTPMasterSecret": totp_secret} if totp_secret else {}


def desired_module_conf(inst, realm, auth, creds, pool) -> dict:
    """The DatabaseInfo line a module keeps in its own config file."""
    return {pool["conf_key"]: _pool_info(auth, creds, pool["key"], pool["db"])}


def desired_dbimport(inst, realm, auth, creds, is_auth_owner) -> dict:
    masks = updater_masks(inst)
    extra = {}
    # dbimport reads every pool from its own file, module pools included
    for pool in extra_pools(inst, realm):
        extra[pool["conf_key"]] = _pool_info(auth, creds, pool["key"], pool["db"])
    return {
        **db_lines(auth, realm, creds),
        **extra,
        # only the auth owner may create and migrate the shared auth database
        "Updates.EnableDatabases": masks["all"] if is_auth_owner else masks["world"],
    }


def desired_authserver(inst, auth, creds, totp_secret: str = "") -> dict:
    install = Path(inst["install"])
    return {
        "LoginDatabaseInfo": _pool_info(auth, creds, "login", auth["auth_db"]),
        "Updates.EnableDatabases": updater_masks(inst)["login"],
        "RealmsStateUpdateDelay": auth["realms_state_update_delay"],
        "LogsDir": str(install / "logs"),
        "PidFile": str(install / "logs" / "authserver.pid"),
        **totp_line(totp_secret),
    }


# --------------------------------------------------------------------------
# conflicts
# --------------------------------------------------------------------------


def validate_realm(entry: dict) -> list[str]:
    """Rules that hold for a single realm, regardless of the others."""
    problems = []
    r, iid = entry["realm"], entry["id"]
    rid = r.get("id")
    if not isinstance(rid, int) or isinstance(rid, bool) or not 1 <= rid <= 255:
        problems.append(f"{iid}: realm id must be a whole number from 1 to 255")
    for field, label in (("port", "world server port"), ("soap_port", "SOAP port"),
                         ("ra_port", "RA port")):
        v = r.get(field)
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 65535:
            problems.append(f"{iid}: {label} must be a port number")
    name = str(r.get("name") or "")
    if not name.strip():
        problems.append(f"{iid}: realm name cannot be empty")
    elif len(name) > 32:
        problems.append(f"{iid}: realm name is longer than the 32 characters "
                        "realmlist allows")
    if not str(r.get("data_dir") or "").startswith("/"):
        problems.append(f"{iid}: DataDir must be an absolute path - it is resolved "
                        "against the server's working directory otherwise")
    for field, label in (("world_db", "world database"),
                         ("characters_db", "characters database")):
        if not str(r.get(field) or "").strip():
            problems.append(f"{iid}: {label} name cannot be empty")
    for field, label in (("address", "address"), ("local_address", "local address")):
        if not str(r.get(field) or "").strip():
            problems.append(f"{iid}: realm {label} cannot be empty - the worldserver "
                            "resolves it at start-up and refuses to run if it cannot")
    return problems


def find_conflicts(realms: list[dict]) -> list[str]:
    """Everything two realms must not share, plus each realm's own rules.

    Each of these silently breaks a multi-realm setup rather than failing
    loudly, so they are checked up front.
    """
    problems = []
    active = [r for r in realms if r["realm"].get("enabled", True)]

    def clashes(field, label, fmt=str):
        seen = {}
        for entry in active:
            v = entry["realm"].get(field)
            if v in (None, ""):
                continue
            seen.setdefault(fmt(v), []).append(entry["id"])
        for value, owners in seen.items():
            if len(owners) > 1:
                problems.append(f"{label} {value} is used by {', '.join(owners)}")

    clashes("id", "realm id")
    clashes("port", "world server port")
    clashes("name", "realm name")
    clashes("world_db", "world database")
    clashes("characters_db", "characters database")
    clashes("data_dir", "DataDir")

    module_dbs = {}
    for entry in active:
        for pool in entry.get("extra_pools", []):
            module_dbs.setdefault(pool["db"], []).append(entry["id"])
    for name, owners in module_dbs.items():
        if len(owners) > 1:
            problems.append(f"module database {name} is used by {', '.join(owners)}")
    clashes("soap_port", "SOAP port")
    clashes("ra_port", "RA port")

    for entry in active:
        problems += validate_realm(entry)
    return problems


# --------------------------------------------------------------------------
# SQL
# --------------------------------------------------------------------------


def sql_quote(text) -> str:
    return "'" + str(text).replace("\\", "\\\\").replace("'", "''") + "'"


# AzerothCore's own data/sql/create/create_mysql.sql grants unlimited resource
# use and GRANT OPTION; matching it keeps a panel-created account
# indistinguishable from one made the documented way.
USER_RESOURCES = ("MAX_QUERIES_PER_HOUR 0 MAX_CONNECTIONS_PER_HOUR 0 "
                  "MAX_UPDATES_PER_HOUR 0")
CHARSET_CLAUSE = "DEFAULT CHARACTER SET UTF8MB4 COLLATE utf8mb4_unicode_ci"


def grant_host(auth: dict) -> str:
    return "localhost" if auth["host"] in ("127.0.0.1", "localhost") else "%"


def instance_databases(auth: dict, entry: dict, inst: dict | None = None) -> list[str]:
    """The shared auth database, this realm's own two, and any module's."""
    names = [auth["auth_db"], entry["realm"]["world_db"], entry["realm"]["characters_db"]]
    if inst:
        names += [p["db"] for p in extra_pools(inst, entry["realm"])]
    return list(dict.fromkeys(names))


def database_names(auth: dict, realms: list[dict], portal=None) -> list[str]:
    names = [auth["auth_db"]]
    for entry in realms:
        if entry["realm"].get("enabled", True):
            names += [entry["realm"]["world_db"], entry["realm"]["characters_db"]]
            names += [p["db"] for p in entry.get("extra_pools", [])]
    if portal:
        names.append(portal[2])
    return list(dict.fromkeys(names))


def create_databases_sql(auth: dict, realms: list[dict], portal=None) -> str:
    lines = ["-- databases (empty; the updater fills them on first start)"]
    for n in database_names(auth, realms, portal):
        lines.append(f"CREATE DATABASE IF NOT EXISTS `{n}` {CHARSET_CLAUSE};")
    return "\n".join(lines)


def create_sql(auth: dict, realms: list[dict], creds_by_instance: dict,
               drop_first: bool = False, portal=None) -> str:
    """The accounts and databases these realms need.

    Same shape as AzerothCore's create_mysql.sql, with two deliberate
    differences:

    * `CREATE USER IF NOT EXISTS` plus `ALTER USER` instead of `DROP USER`.
      Dropping an account revokes every grant it holds, which in a multi-realm
      setup means breaking the realms that share it. `drop_first` restores the
      upstream behaviour when it is genuinely wanted.
    * Databases and grants are per realm rather than the fixed
      acore_world/characters/auth trio.

    `portal` is the player portal's (user, password, database) from
    portal_grant(): one more account, granted its own database only.
    """
    host = grant_host(auth)
    grants = account_grants(auth, realms, creds_by_instance, portal)
    lines = ["-- accounts"]
    for (user, password), databases in grants.items():
        if not user:
            continue
        if drop_first:
            lines.append(f"DROP USER IF EXISTS {sql_quote(user)}@{sql_quote(host)};")
        lines.append(
            f"CREATE USER IF NOT EXISTS {sql_quote(user)}@{sql_quote(host)} "
            f"IDENTIFIED BY {sql_quote(password)} WITH {USER_RESOURCES};")
        # the account may already have existed with a different password
        lines.append(f"ALTER USER {sql_quote(user)}@{sql_quote(host)} "
                     f"IDENTIFIED BY {sql_quote(password)};")

    lines += ["", "-- databases, only if they do not exist"]
    for name in database_names(auth, realms, portal):
        lines.append(f"CREATE DATABASE IF NOT EXISTS `{name}` {CHARSET_CLAUSE};")

    lines += ["", "-- grants"]
    for (user, password), databases in grants.items():
        if not user:
            continue
        for name in databases:
            lines.append(f"GRANT ALL PRIVILEGES ON `{name}` . * "
                         f"TO {sql_quote(user)}@{sql_quote(host)} WITH GRANT OPTION;")
    lines += ["", "FLUSH PRIVILEGES;"]
    return "\n".join(lines)


def account_grants(auth: dict, realms: list[dict], creds_by_instance: dict,
                   portal=None) -> dict:
    """{(user, password): [databases]} - what each account needs access to.

    Deliberately not "grant everything to one account": the login account gets
    the shared auth database, and each realm's world and characters accounts
    get only that realm's two databases.
    """
    grants: dict[tuple, list[str]] = {}

    def add(cred, database):
        grants.setdefault(cred, [])
        if database not in grants[cred]:
            grants[cred].append(database)

    for entry in realms:
        if not entry["realm"].get("enabled", True):
            continue
        creds = creds_by_instance.get(entry["id"])
        if not creds:
            continue
        add(creds["login"], auth["auth_db"])
        add(creds["world"], entry["realm"]["world_db"])
        add(creds["characters"], entry["realm"]["characters_db"])
        for pool in entry.get("extra_pools", []):
            if pool["key"] in creds:
                add(creds[pool["key"]], pool["db"])
    if portal:
        add((portal[0], portal[1]), portal[2])
    return grants


def password_conflicts(grants: dict) -> list[str]:
    """One user cannot have two passwords."""
    seen: dict[str, str] = {}
    problems = []
    for (user, password) in grants:
        if user in seen and seen[user] != password:
            problems.append(f"database user '{user}' is configured with two different "
                            "passwords - give it one password, or use separate users")
        seen[user] = password
    return list(dict.fromkeys(problems))


def grant_sql(auth: dict, realms: list[dict], creds_by_instance: dict,
              portal=None) -> str:
    return create_sql(auth, realms, creds_by_instance, portal=portal)


def realmlist_sql(auth: dict, realms: list[dict]) -> str:
    """Upsert one row per realm.

    icon and timezone are left to the worldserver, which overwrites them from
    its own RealmZone config on first start (World.cpp), so they are only set
    on insert. flag starts at 0 = online-and-visible; the servers manage it
    from there.
    """
    lines = [f"-- realm registry in {auth['auth_db']}.realmlist",
             "-- flag 0 = visible; the realm list query is WHERE flag <> 3"]
    for entry in realms:
        r = entry["realm"]
        if not r.get("enabled", True):
            continue
        lines.append(
            "INSERT INTO `realmlist` "
            "(`id`,`name`,`address`,`localAddress`,`localSubnetMask`,`port`,`icon`,`flag`,"
            "`timezone`,`allowedSecurityLevel`,`population`,`gamebuild`) VALUES ("
            f"{int(r['id'])},{sql_quote(r['name'])},{sql_quote(r['address'])},"
            f"{sql_quote(r['local_address'])},{sql_quote(r['subnet_mask'])},{int(r['port'])},"
            f"0,0,1,0,0,{int(r['gamebuild'])})"
            " ON DUPLICATE KEY UPDATE "
            "`name`=VALUES(`name`),`address`=VALUES(`address`),"
            "`localAddress`=VALUES(`localAddress`),`localSubnetMask`=VALUES(`localSubnetMask`),"
            "`port`=VALUES(`port`),`gamebuild`=VALUES(`gamebuild`);"
        )
    return "\n".join(lines)


def prune_sql(auth: dict, realms: list[dict]) -> str:
    keep = [int(e["realm"]["id"]) for e in realms if e["realm"].get("enabled", True)]
    if not keep:
        return ""
    ids = ",".join(str(k) for k in sorted(keep))
    return (f"-- rows for realms acbuild does not manage (review before running)\n"
            f"-- DELETE FROM `realmlist` WHERE `id` NOT IN ({ids});")


def reset_flags_sql(realms: list[dict]) -> str:
    keep = [int(e["realm"]["id"]) for e in realms if e["realm"].get("enabled", True)]
    ids = ",".join(str(k) for k in sorted(keep)) or "0"
    return (f"-- clears a stuck flag 3 (mid-start 1 + authserver's offline 2)\n"
            f"UPDATE `realmlist` SET `flag` = 0 WHERE `id` IN ({ids});")
