#!/usr/bin/env python3
"""
acbuild - a small web control panel for the AzerothCore installations on this
server.

Shows the version (last commit date) of every installation and runs the five
steps of the Linux core installation guide against a chosen one:

    pull -> wipe build dir -> cmake -> make -jN -> make install

Standard library only: no pip, no node, nothing to install. Run it with

    ./run.sh            (listens on 127.0.0.1:8770)

and open http://127.0.0.1:8770/ - or tunnel to it with
    ssh -L 8770:127.0.0.1:8770 <this-host>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import clientdata
import confparse
import dbdata
import modcommands
import realms
import services
import common
from common import (APP_DIR, CONFIG_PATH, SECRETS_PATH, RUN_DIR, ID_RE, ConfigError,
                    load_config, validate_instance, iso, now_iso, load_secrets,
                    save_secrets, mask_values, redact, load_raw_config, child_env,
                    mysql_available, mysql_creds, _cnf_value, mysql_exec,
                    auth_service_spec, world_service_specs, service_specs,
                    console_send)

STATIC_DIR = APP_DIR / "static"
LOG_DIR = APP_DIR / "logs"
CONFIG_BACKUPS = APP_DIR / "config-backups"
CONF_BACKUPS = APP_DIR / "conf-backups"
EXPORTS = APP_DIR / "exports"
IMPORTS = APP_DIR / "imports"
DB_DUMPS = APP_DIR / "db-dumps"
DATA_EXPORTS = APP_DIR / "data-exports"
VERSION_SETS = APP_DIR / "version-sets"
CACHE_DIR = APP_DIR / "cache"
DOWNLOAD_DIR = APP_DIR / "downloads"
KEEP_BACKUPS = 20

STEP_ORDER = ["pull", "clean", "patch", "cmake", "make", "install", "realmconf", "confimport", "dbcreate", "dbwipe", "realmdb", "clientdata", "charcopy", "dataexport", "dataimport"]
STEP_LABELS = {
    "pull": "Pull source",
    "clean": "Wipe build directory",
    "patch": "Apply local patches",
    "cmake": "Configure (cmake)",
    "make": "Build (make -j)",
    "install": "Install (make install)",
    "realmconf": "Apply realm config",
    "confimport": "Apply imported settings",
    "dbcreate": "Create databases and users",
    "dbwipe": "Wipe this realm's databases",
    "realmdb": "Register realms",
    "clientdata": "Fetch client data",
    "charcopy": "Copy a character to another realm",
    "dataexport": "Export this realm's databases",
    "dataimport": "Import databases into this realm",
}

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
PROGRESS_RE = re.compile(r"^\[\s*(\d{1,3})%\]")
MAX_MEMORY_LINES = 40000

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def validate_config_dict(raw) -> list[str]:
    """Collect *every* problem with a candidate config, not just the first.

    load_config() raises on the first error because it only ever reads a file
    that was already accepted here; the editor needs the whole list so a save
    does not turn into five round trips.
    """
    if not isinstance(raw, dict):
        return ["the top level must be a JSON object"]
    errors: list[str] = []

    defaults = raw.get("defaults", {})
    if not isinstance(defaults, dict):
        errors.append("'defaults' must be an object")
        defaults = {}
    if "cmake_args" in defaults and not _is_str_list(defaults["cmake_args"]):
        errors.append("defaults.cmake_args must be a list of strings")
    if "jobs" in defaults and _bad_jobs(defaults["jobs"]):
        errors.append("defaults.jobs must be a whole number between 1 and 256")

    if "patches_dir" in raw and not (isinstance(raw["patches_dir"], str)
                                     and Path(raw["patches_dir"]).is_absolute()):
        errors.append("patches_dir must be an absolute path")

    insts = raw.get("instances")
    if not isinstance(insts, list) or not insts:
        errors.append("'instances' must be a non-empty list")
        return errors

    seen: set[str] = set()
    for n, item in enumerate(insts, 1):
        if not isinstance(item, dict):
            errors.append(f"instance #{n}: must be an object")
            continue
        iid = str(item.get("id", "") or "")
        where = f"instance '{iid}'" if iid else f"instance #{n}"
        if not iid:
            errors.append(f"{where}: 'id' is required")
        elif not ID_RE.match(iid):
            errors.append(f"{where}: id may only contain letters, digits, '.', '-' and '_'"
                          " (it is used in URLs and log file names)")
        elif iid in seen:
            errors.append(f"{where}: duplicate id - ids must be unique")
        seen.add(iid)

        if "jobs" in item and _bad_jobs(item["jobs"]):
            errors.append(f"{where}: jobs must be a whole number between 1 and 256")
        if "stop_grace" in item:
            try:
                if not 1 <= float(item["stop_grace"]) <= 3600:
                    raise ValueError
            except (TypeError, ValueError):
                errors.append(f"{where}: stop_grace must be a number of seconds "
                              "between 1 and 3600")
        for key in ("cmake_args", "cmake_extra"):
            if key in item and not _is_str_list(item[key]):
                errors.append(f"{where}: {key} must be a list of strings")

        mods = item.get("modules", [])
        if not isinstance(mods, list):
            errors.append(f"{where}: 'modules' must be a list")
        else:
            mseen = set()
            for mn, mod in enumerate(mods, 1):
                if not isinstance(mod, dict):
                    errors.append(f"{where}: module #{mn} must be an object")
                    continue
                name = str(mod.get("name", "") or "")
                if not name:
                    errors.append(f"{where}: module #{mn} needs a 'name'")
                elif "/" in name or name.startswith("."):
                    errors.append(f"{where}: module '{name}' - name is a directory under "
                                  "modules/, it cannot contain '/' or start with '.'")
                elif name in mseen:
                    errors.append(f"{where}: module '{name}' listed twice")
                mseen.add(name)

        errors += [f"{where}: {e}" for e in patch_entry_errors(item.get("patches"))]

        # path rules, reusing exactly what the runner enforces
        probe = dict(item)
        probe.setdefault("modules", [])
        try:
            validate_instance(probe)
        except ConfigError as exc:
            msg = str(exc)
            errors.append(msg if msg.startswith(where) else f"{where}: {msg.split(': ', 1)[-1]}")

    errors += _validate_realms(raw, insts, seen)

    # two instances sharing one bad id produce the same complaint twice
    return list(dict.fromkeys(errors))


def _validate_realms(raw: dict, insts: list, ids: set) -> list[str]:
    """The realm layout, checked with the same rules the apply step uses.

    Worth being strict here: every one of these mistakes produces a server that
    starts happily and then misbehaves - a duplicate RealmID drops sessions, a
    shared characters DB corrupts two realms into one, a relative DataDir loads
    whatever the working directory happens to hold.
    """
    errors = []
    auth = raw.get("auth")
    if auth is not None:
        if not isinstance(auth, dict):
            return ["'auth' must be an object"]
        owner = auth.get("owner", "")
        if owner and owner not in ids:
            errors.append(f"auth.owner '{owner}' is not one of the configured "
                          f"installations ({', '.join(sorted(ids)) or 'none'})")
        if "port" in auth and _bad_port(auth["port"]):
            errors.append("auth.port must be a port number")
        if "realms_state_update_delay" in auth and _bad_jobs(auth["realms_state_update_delay"]):
            errors.append("auth.realms_state_update_delay must be a whole number of seconds")
        for field in ("host", "user", "auth_db"):
            if field in auth and not str(auth[field] or "").strip():
                errors.append(f"auth.{field} cannot be empty")
        pools = auth.get("pools")
        if pools is not None:
            if not isinstance(pools, dict):
                errors.append("auth.pools must be an object")
            else:
                for pool, entry in pools.items():
                    if pool not in realms.POOLS:
                        errors.append(f"auth.pools has an unknown pool {pool!r} - "
                                      f"expected {', '.join(realms.POOLS)}")
                        continue
                    if not isinstance(entry, dict):
                        errors.append(f"auth.pools.{pool} must be an object")
                    elif "user" in entry and not str(entry["user"] or "").strip():
                        errors.append(f"auth.pools.{pool}.user cannot be empty")

    if "realm_address" in raw and not isinstance(raw["realm_address"], str):
        errors.append("realm_address must be a string")

    entries = []
    for index, item in enumerate(insts):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        iid = item["id"]
        realm = item.get("realm")
        if realm is None:
            realm = {}
        if not isinstance(realm, dict):
            errors.append(f"instance '{iid}': 'realm' must be an object")
            continue
        for field, label in (("id", "realm.id"), ("port", "realm.port"),
                             ("soap_port", "realm.soap_port"), ("ra_port", "realm.ra_port"),
                             ("gamebuild", "realm.gamebuild")):
            if field in realm and not isinstance(realm[field], int):
                errors.append(f"instance '{iid}': {label} must be a whole number")
        for field in ("name", "address", "local_address", "subnet_mask",
                      "world_db", "characters_db", "data_dir"):
            if field in realm and not isinstance(realm[field], str):
                errors.append(f"instance '{iid}': realm.{field} must be a string")
        if realm.get("db_passwords"):
            errors.append(
                f"instance '{iid}': realm.db_passwords cannot live in instances.json - "
                "that file is world readable and meant to be shareable. Per-install "
                "passwords go in secrets.json (0600) under "
                f'instances.{iid}, which the Database tab writes for you.')
        override = realm.get("db_users")
        if override is not None:
            if not isinstance(override, dict):
                errors.append(f"instance '{iid}': realm.db_users must be an object")
            else:
                for pool in override:
                    if pool not in realms.POOLS:
                        errors.append(f"instance '{iid}': realm.db_users has an "
                                      f"unknown pool {pool!r}")
        try:
            merged = dict(item)
            merged.setdefault("install", "")
            if merged["install"]:
                entries.append({
                    "id": iid,
                    "realm": realms.realm_settings(
                        merged, index, raw.get("realm_address") or "127.0.0.1"),
                })
        except (KeyError, TypeError, ValueError):
            pass

    # single-realm rules always apply; the cross-realm ones need a second realm
    for entry in entries:
        errors += realms.validate_realm(entry)
    if len(entries) > 1:
        errors += realms.find_conflicts(entries)
    return errors


def _bad_port(v) -> bool:
    try:
        return not (1 <= int(v) <= 65535)
    except (TypeError, ValueError):
        return True


def _is_str_list(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _bad_jobs(v) -> bool:
    try:
        return not (1 <= int(v) <= 256)
    except (TypeError, ValueError):
        return True


def save_config_text(text: str) -> list[str]:
    """Validate then atomically replace instances.json. Returns [] on success."""
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"JSON syntax error at line {exc.lineno}, column {exc.colno}: {exc.msg}"]
    errors = validate_config_dict(raw)
    if errors:
        return errors

    CONFIG_BACKUPS.mkdir(parents=True, exist_ok=True)
    if CONFIG_PATH.is_file():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(CONFIG_PATH, CONFIG_BACKUPS / f"instances-{stamp}.json")
        old_backups = sorted(CONFIG_BACKUPS.glob("instances-*.json"))
        for stale in old_backups[:-KEEP_BACKUPS]:
            try:
                stale.unlink()
            except OSError:
                pass

    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    tmp.write_text(json.dumps(raw, indent=2) + "\n")
    os.replace(tmp, CONFIG_PATH)   # atomic: readers never see a half file
    return []


def list_backups() -> list[dict]:
    if not CONFIG_BACKUPS.is_dir():
        return []
    out = []
    for f in sorted(CONFIG_BACKUPS.glob("instances-*.json"), reverse=True):
        st = f.stat()
        out.append({"name": f.name, "saved": iso(st.st_mtime), "size": st.st_size})
    return out


# Transports git will happily use that execute a command rather than talk to a
# server. Harmless from a trusted local config, but this URL arrives from a
# form, so the odd ones out are refused by name.
_BAD_URL_SCHEMES = ("ext::", "ext:", "fd::")


def probe_remote(url: str) -> dict:
    """Ask a git URL what it is, before committing to cloning it.

    Returns the default branch and the full branch list, so the Playerbot
    branch on the playerbots fork can be picked from a list rather than
    remembered and typed.
    """
    url = (url or "").strip()
    out = {"url": url}
    if not url:
        return {**out, "error": "enter a git url"}
    low = url.lower()
    if low.startswith(_BAD_URL_SCHEMES):
        return {**out, "error": "that git transport runs a command rather than "
                                "fetching a repository, so it is not allowed here"}
    looks_remote = ("://" in url) or ("@" in url and ":" in url)
    if not looks_remote and not url.startswith("/"):
        return {**out, "error": "expected an https://, ssh:// or git@host:path url, "
                                "or an absolute path to a local repository"}

    rc, head, err = capture(["git", "ls-remote", "--symref", url, "HEAD"], timeout=45)
    if rc != 0:
        text = (err or "").strip()
        lines = text.splitlines()
        detail = lines[-1] if lines else "git could not read that url"
        # git asks for a username when a repository is missing *or* private, and
        # with prompts disabled that surfaces as a confusing terminal error
        if "terminal prompts disabled" in text or "Authentication failed" in text:
            detail = ("not found, or it is private and needs credentials this panel "
                      "does not have")
        elif "not found" in text.lower() or "does not exist" in text.lower():
            detail = "repository not found"
        return {**out, "error": detail}

    default = ""
    for line in head.splitlines():
        if line.startswith("ref:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].startswith("refs/heads/"):
                default = parts[1][len("refs/heads/"):]
            break

    rc, heads, _ = capture(["git", "ls-remote", "--heads", url], timeout=45)
    branches = []
    if rc == 0:
        for line in heads.splitlines():
            bits = line.split("\t")
            if len(bits) == 2 and bits[1].startswith("refs/heads/"):
                branches.append(bits[1][len("refs/heads/"):])
    branches.sort()
    if default and default not in branches:
        branches.insert(0, default)

    name = url.rstrip("/").rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[:-4]
    out.update(ok=True, default_branch=default or (branches[0] if branches else ""),
               branches=branches, repo_name=name,
               suggested_id=re.sub(r"[^A-Za-z0-9._-]", "-", name) or "install")
    return out


def probe_target(path: str) -> dict:
    """Is this path usable as the source tree of a new installation?"""
    out = {"input": path}
    given = (path or "").strip()
    if not given:
        return {**out, "error": "enter a path"}
    target = Path(given).expanduser()
    if not target.is_absolute():
        return {**out, "error": "must be an absolute path"}
    if len(target.parts) < 3:
        return {**out, "error": f"{target} is too close to the filesystem root"}

    out["path"] = str(target)
    out["exists"] = target.exists()
    out["is_repo"] = (target / ".git").exists()
    if target.exists():
        if not target.is_dir():
            return {**out, "error": f"{target} exists and is not a directory"}
        try:
            entries = list(target.iterdir())
        except OSError as exc:
            return {**out, "error": str(exc)}
        out["empty"] = not entries
        if entries and not out["is_repo"]:
            out["error"] = (f"{target} already has {len(entries)} entries in it and is "
                            "not a git checkout - git will not clone into it")
    else:
        out["empty"] = True
        parent = target.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        out["parent"] = str(parent)
        if not os.access(parent, os.W_OK):
            owner = ""
            try:
                import pwd
                owner = f" (owned by {pwd.getpwuid(Path(parent).stat().st_uid).pw_name})"
            except (OSError, KeyError, ImportError):
                pass
            out["error"] = (
                f"{parent} is not writable{owner}, so the clone cannot create "
                f"{target.name} there. Create the directory as root and hand it over "
                f"first:  sudo install -d -o $USER -g $USER {target}")

    out["build"] = str(target / "build")
    out["install"] = str(target / "env" / "dist")
    name = target.name
    out["suggested_id"] = re.sub(r"[^A-Za-z0-9._-]", "-", name) or "install"
    return out


def probe_path(given: str) -> dict:
    """Inspect a path so 'Add installation' can fill itself in.

    Accepts either the source tree or its parent - pointing at
    /mnt/disks/data/azbotsprod finds the azerothcore-wotlk checkout inside it,
    which is how the playerbots installs are laid out.
    """
    out = {"input": given}
    if not given.strip():
        return {**out, "error": "enter a path"}
    path = Path(given.strip()).expanduser()
    if not path.is_absolute():
        return {**out, "error": "must be an absolute path"}

    src = path
    if not (src / "CMakeLists.txt").is_file():
        for sub in ("azerothcore-wotlk", "azerothcore"):
            if (src / sub / "CMakeLists.txt").is_file():
                src = src / sub
                break

    out["source"] = str(src)
    out["exists"] = src.is_dir()
    out["looks_like_core"] = (src / "CMakeLists.txt").is_file() and (src / "src").is_dir()
    out["build"] = str(src / "build")
    out["install"] = str(src / "env" / "dist")
    out["is_repo"] = (src / ".git").exists()
    if out["is_repo"]:
        _, url, _ = capture(["git", "remote", "get-url", "origin"], cwd=src)
        out["repo"] = url
        _, br, _ = capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=src)
        out["branch"] = "" if br in ("HEAD", "") else br

    name = src.name
    if name in ("azerothcore-wotlk", "azerothcore") and src.parent != Path("/"):
        name = src.parent.name
    out["suggested_id"] = re.sub(r"[^A-Za-z0-9._-]", "-", name) or "install"
    out["suggested_label"] = name

    mods = []
    mdir = src / "modules"
    if mdir.is_dir():
        for child in sorted(mdir.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or child.name in _NOT_MODULES:
                continue
            if not (child / "CMakeLists.txt").is_file() and not (child / ".git").exists():
                continue
            entry = {"name": child.name, "repo": "", "branch": ""}
            if (child / ".git").exists():
                _, u, _ = capture(["git", "remote", "get-url", "origin"], cwd=child)
                entry["repo"] = u
                _, b, _ = capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=child)
                entry["branch"] = "" if b in ("HEAD", "") else b
            mods.append(entry)
    out["modules"] = mods
    return out


def module_path(inst: dict, mod: dict) -> Path:
    return Path(inst["source"]) / "modules" / mod["name"]


# Directories under modules/ that ship with the core and are not modules.
_NOT_MODULES = {"__pycache__"}


def resolved_modules(inst: dict) -> list[dict]:
    """Configured modules, plus any others already sitting in modules/.

    AzerothCore's cmake picks up every directory under modules/ at configure
    time, so the panel does the same. A module cloned by hand - or by someone
    else - still gets a version row and still gets pulled, without anyone
    having to remember to also add it to instances.json. Declaring it there is
    still worth doing: that is what pins its branch and lets the panel clone it
    from scratch onto a new install.
    """
    out: list[dict] = []
    seen: set[str] = set()
    for mod in inst.get("modules", []):
        entry = dict(mod)
        entry["declared"] = True
        out.append(entry)
        seen.add(entry["name"])

    if not inst.get("discover_modules", True):
        return out

    mdir = Path(inst["source"]) / "modules"
    if not mdir.is_dir():
        return out
    for child in sorted(mdir.iterdir()):
        name = child.name
        if name in seen or name.startswith(".") or name in _NOT_MODULES:
            continue
        if not child.is_dir():
            continue
        # a module is a directory with its own CMakeLists.txt, a git checkout,
        # or both - anything else under modules/ is not ours to touch
        if not (child / "CMakeLists.txt").is_file() and not (child / ".git").exists():
            continue
        entry = {"name": name, "declared": False, "repo": "", "branch": ""}
        if (child / ".git").exists():
            _, url, _ = capture(["git", "remote", "get-url", "origin"], cwd=child)
            entry["repo"] = url
            _, br, _ = capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=child)
            entry["branch"] = "" if br in ("HEAD", "") else br
        out.append(entry)
    return out


# --------------------------------------------------------------------------
# git / filesystem inspection
# --------------------------------------------------------------------------


def capture(argv, cwd=None, timeout=30):
    try:
        p = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
            env=child_env(),
        )
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def git_info(path: Path, expected_branch: str = "") -> dict:
    """Everything the UI shows about one checkout."""
    info = {
        "path": str(path),
        "exists": path.is_dir(),
        "is_repo": (path / ".git").exists(),
        "expected_branch": expected_branch,
    }
    if not info["is_repo"]:
        return info

    rc, out, _ = capture(
        ["git", "log", "-1", "--format=%H%x1f%h%x1f%cI%x1f%s%x1f%an"], cwd=path
    )
    if rc == 0 and out:
        sha, short, date, subject, author = (out.split("\x1f") + [""] * 5)[:5]
        info.update(sha=sha, short=short, date=date, subject=subject, author=author)

    _, branch, _ = capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
    info["branch"] = branch
    info["detached"] = branch == "HEAD"
    if info["detached"]:
        _, names, _ = capture(
            ["git", "describe", "--all", "--exact-match", "HEAD"], cwd=path
        )
        info["describe"] = names
    else:
        _, tag, _ = capture(["git", "describe", "--tags", "--always"], cwd=path)
        info["describe"] = tag

    _, url, _ = capture(["git", "remote", "get-url", "origin"], cwd=path)
    info["remote"] = url

    _, dirty, _ = capture(["git", "status", "--porcelain"], cwd=path)
    lines = [l for l in dirty.splitlines() if l.strip()]
    info["dirty"] = len(lines)
    info["dirty_files"] = lines[:20]

    # how far behind origin we are, using the tracking branch when there is one
    upstream = f"origin/{expected_branch}" if expected_branch else ""
    rc, tracked, _ = capture(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        cwd=path,
    )
    if rc == 0 and tracked:
        upstream = tracked
    if upstream:
        rc, counts, _ = capture(
            ["git", "rev-list", "--left-right", "--count", f"HEAD...{upstream}"],
            cwd=path,
        )
        if rc == 0 and counts:
            ahead, behind = (counts.split() + ["0", "0"])[:2]
            info["upstream"] = upstream
            info["ahead"] = int(ahead)
            info["behind"] = int(behind)
            rc, rdate, _ = capture(
                ["git", "log", "-1", "--format=%h%x1f%cI%x1f%s", upstream], cwd=path
            )
            if rc == 0 and rdate:
                rshort, rd, rsubj = (rdate.split("\x1f") + [""] * 3)[:3]
                info["remote_short"] = rshort
                info["remote_date"] = rd
                info["remote_subject"] = rsubj

    fetch_head = path / ".git" / "FETCH_HEAD"
    if fetch_head.exists():
        info["fetched_at"] = iso(fetch_head.stat().st_mtime)
    return info


_size_cache: dict[str, tuple[float, int]] = {}


def dir_size(path: Path, max_age=120) -> int | None:
    key = str(path)
    now = time.time()
    hit = _size_cache.get(key)
    if hit and now - hit[0] < max_age:
        return hit[1]
    if not path.is_dir():
        return None
    rc, out, _ = capture(["du", "-sbx", str(path)], timeout=20)
    if rc != 0:
        return None
    try:
        size = int(out.split()[0])
    except (ValueError, IndexError):
        return None
    _size_cache[key] = (now, size)
    return size


def build_info(inst: dict) -> dict:
    build = Path(inst["build"])
    cache = build / "CMakeCache.txt"
    info = {
        "path": str(build),
        "exists": build.is_dir(),
        "configured": cache.is_file(),
        "size": dir_size(build) if build.is_dir() else None,
    }
    if cache.is_file():
        info["configured_at"] = iso(cache.stat().st_mtime)
        text = cache.read_text(errors="replace")
        for key, field in (
            ("CMAKE_INSTALL_PREFIX:PATH=", "prefix"),
            ("CMAKE_BUILD_TYPE:STRING=", "build_type"),
            ("CMAKE_HOME_DIRECTORY:INTERNAL=", "source"),
        ):
            m = re.search("^" + re.escape(key) + "(.*)$", text, re.M)
            if m:
                info[field] = m.group(1).strip()
    return info


def install_info(inst: dict) -> dict:
    prefix = Path(inst["install"])
    binaries = []
    bindir = prefix / "bin"
    if bindir.is_dir():
        for f in sorted(bindir.iterdir()):
            if f.is_file() and os.access(f, os.X_OK):
                st = f.stat()
                binaries.append({"name": f.name, "mtime": iso(st.st_mtime), "size": st.st_size})
    return {
        "path": str(prefix),
        "exists": prefix.is_dir(),
        "binaries": binaries,
        "newest": max((b["mtime"] for b in binaries), default=None),
    }


def client_data_brief(inst: dict, index: int) -> dict:
    """Cheap DataDir summary for the cards.

    Deliberately only stats the directories rather than counting their
    contents: maps/ alone holds thousands of files and this runs on every poll.
    """
    raw = load_raw_config()
    realm = realms.realm_settings(inst, index, raw.get("realm_address") or "127.0.0.1")
    path = Path(realm["data_dir"])
    marker = clientdata.read_marker(path)
    return {
        "path": str(path),
        "present": all((path / d).is_dir() for d in clientdata.REQUIRED_DIRS),
        "tag": (marker or {}).get("tag"),
        "extracted_at": (marker or {}).get("extracted_at"),
    }


def instance_state(inst: dict, index: int = 0) -> dict:
    state = {
        "id": inst["id"],
        "label": inst["label"],
        "flavor": inst.get("flavor", ""),
        "source": inst["source"],
        "repo": inst.get("repo", ""),
        "branch": inst.get("branch", ""),
        "jobs": inst["jobs"],
        "core": git_info(Path(inst["source"]), inst.get("branch", "")),
        "modules": [],
        "build": build_info(inst),
        "install": install_info(inst),
        "client_data": client_data_brief(inst, index),
        "patches": [],
        "patches_stray": 0,
        "patches_offered": 0,
    }
    for p in all_patches(inst):
        st = patch_state(p)
        state["patches_offered"] += 1
        if p["selected"]:
            state["patches"].append({"name": p["name"], "target": p["target"], "state": st})
        elif st in ("applied", "outdated"):
            state["patches_stray"] += 1
    for mod in resolved_modules(inst):
        m = git_info(module_path(inst, mod), mod.get("branch", ""))
        m["name"] = mod["name"]
        m["repo"] = mod.get("repo", "") or m.get("remote", "")
        m["declared"] = mod.get("declared", False)
        state["modules"].append(m)
    return state


# --------------------------------------------------------------------------
# secrets - kept out of instances.json so the registry stays shareable
# --------------------------------------------------------------------------


def secrets_status(sec: dict) -> dict:
    per_pool = sec.get("db_passwords") or {}
    return {
        "has_db_password": bool(sec.get("db_password")),
        "pools": {pool: bool(per_pool.get(pool) or sec.get("db_password"))
                  for pool in realms.POOLS},
        "pool_shared": {pool: not per_pool.get(pool) and bool(sec.get("db_password"))
                        for pool in realms.POOLS},
        "admin_user": sec.get("admin_user", ""),
        "has_admin_password": bool(sec.get("admin_password")),
        "instances": {inst: sorted(pools) for inst, pools
                      in (sec.get("instances") or {}).items()},
        "path": str(SECRETS_PATH),
    }


# --------------------------------------------------------------------------
# mysql
# --------------------------------------------------------------------------


def explain_mysql_error(err: str, user: str = "") -> list[str]:
    """Turn the two access errors that actually happen into an explanation.

    1698 in particular is not a wrong password: the account authenticates with
    a plugin that takes no password at all (auth_socket on Ubuntu, where
    root@localhost only works over the unix socket as the OS root user). The
    raw message reads exactly like a bad password, so it gets spelled out.
    """
    text = err or ""
    lines = []
    if "1698" in text:
        lines += [
            f"'{user or 'that account'}' authenticates with the auth_socket plugin,",
            "which accepts no password and only works over the unix socket when",
            "the operating-system user matches. That is Ubuntu's default for",
            "root@localhost. acbuild runs as your normal user and refuses to run",
            "as root, so it cannot use that account at all.",
            "",
            "Create an admin account that authenticates with a password - the",
            "Database tab has a 'Set up an admin account' button that writes the",
            "one command to run.",
        ]
    elif "1045" in text:
        lines += [
            f"'{user or 'that account'}' was refused. Either the password is wrong,",
            "or the account exists only for a different host - an account created",
            "as user@'localhost' does not match a TCP connection when the server",
            "runs with skip_name_resolve on.",
        ]
    return lines


def admin_bootstrap_sql(user: str, password: str, host: str = "localhost") -> str:
    return (
        f"CREATE USER IF NOT EXISTS {realms.sql_quote(user)}@{realms.sql_quote(host)} "
        f"IDENTIFIED BY {realms.sql_quote(password)};\n"
        f"ALTER USER {realms.sql_quote(user)}@{realms.sql_quote(host)} "
        f"IDENTIFIED BY {realms.sql_quote(password)};\n"
        f"GRANT ALL PRIVILEGES ON *.* TO {realms.sql_quote(user)}@{realms.sql_quote(host)} "
        "WITH GRANT OPTION;\n"
        "FLUSH PRIVILEGES;\n"
    )


def mysql_dump(database: str, creds: dict, dest: Path, timeout: int = 1800):
    """mysqldump one database to a file, credentials via an option file."""
    if not shutil.which("mysqldump"):
        return 127, "mysqldump is not installed"
    tmp_dir = Path(tempfile.mkdtemp(prefix="acbuild-dump-"))
    try:
        cnf = tmp_dir / "my.cnf"
        cnf.write_text(
            "[client]\n"
            f"host={_cnf_value(creds['host'])}\n"
            f"port={int(creds['port'])}\n"
            f"user={_cnf_value(creds['user'])}\n"
            f"password={_cnf_value(creds['password'])}\n"
        )
        os.chmod(cnf, 0o600)
        try:
            with open(dest, "wb") as out:
                proc = subprocess.run(
                    ["mysqldump", f"--defaults-extra-file={cnf}",
                     "--single-transaction", "--routines", "--events", database],
                    stdout=out, stderr=subprocess.PIPE, timeout=timeout, env=child_env())
            return proc.returncode, proc.stderr.decode(errors="replace").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, str(exc)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# --------------------------------------------------------------------------
# realm layout
# --------------------------------------------------------------------------

CONF_FILES = ("worldserver.conf", "dbimport.conf", "authserver.conf")


def local_addresses() -> set:
    """Every IP this machine actually answers on.

    Worth checking because the address a realm advertises is not the address
    anything binds to: the worldserver listens on 0.0.0.0, so it comes up
    perfectly while handing clients an address that leads nowhere. A DHCP lease
    moving is enough to cause it, and the symptom is a client that logs in,
    sees the realm, and then hangs on connect.
    """
    found = set()
    rc, out, _ = capture(["ip", "-4", "-o", "addr", "show"])
    if rc == 0:
        for line in (out or "").splitlines():
            m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)", line)
            if m:
                found.add(m.group(1))
    if not found:                       # no iproute2, or something unexpected
        rc, out, _ = capture(["hostname", "-I"])
        if rc == 0:
            found.update(out.split())
    return found


def realmlist_drift(ctx: dict, entries: list) -> list:
    """Config values that have not been written to `realmlist` yet.

    The panel used to validate the config and stop there, which hid a whole
    class of problem: the authserver serves the *table*, so a correct config
    that was never registered looks fine everywhere except to players. Editing
    the address and not running Register realms is exactly how an outside
    player ends up stuck at the realm list.
    """
    auth = ctx["auth"]
    creds = mysql_creds(auth, ctx["sec"])
    if not creds or not mysql_available():
        return []
    rc, out, _ = mysql_exec(
        "SELECT id, name, address, localAddress, port, gamebuild FROM realmlist;",
        creds, auth["auth_db"])
    if rc:
        return []
    live = {}
    for line in (out or "").splitlines()[1:]:
        f = line.split("\t")
        if len(f) == 6:
            live[int(f[0])] = {"name": f[1], "address": f[2],
                               "local_address": f[3], "port": int(f[4]),
                               "gamebuild": int(f[5])}
    out_msgs = []
    for entry in entries:
        realm = entry["realm"]
        row = live.get(int(realm["id"]))
        if row is None:
            out_msgs.append(f"realm {realm['id']} ({entry['id']}) is not in "
                            "realmlist at all - run Register realms, or clients "
                            "will not see it")
            continue
        differs = []
        for key, label in (("address", "address"), ("local_address", "local address"),
                           ("port", "port"), ("name", "name"),
                           ("gamebuild", "gamebuild")):
            want = realm.get(key)
            if want in (None, ""):
                continue
            if str(row[key]) != str(want):
                differs.append(f"{label} {row[key]!r} -> {want!r}")
        if differs:
            out_msgs.append(
                f"realm {realm['id']} ({entry['id']}) is registered with "
                + ", ".join(differs)
                + " - the authserver serves the table, not the config, so run "
                  "Register realms to apply it")
    return out_msgs


def is_private_v4(value: str) -> bool:
    """RFC1918, loopback, link-local or carrier-grade NAT."""
    try:
        parts = [int(x) for x in value.split(".")]
    except ValueError:
        return False
    if len(parts) != 4 or any(p < 0 or p > 255 for p in parts):
        return False
    a, b = parts[0], parts[1]
    return (a == 10 or a == 127 or (a == 172 and 16 <= b <= 31)
            or (a == 192 and b == 168) or (a == 169 and b == 254)
            or (a == 100 and 64 <= b <= 127))


def address_warnings(entries: list) -> list:
    """Realm addresses that cannot reach the clients they are handed to.

    The two columns are not interchangeable. `localAddress` is given to
    clients inside `localSubnetMask`; everyone else gets `address`. So the
    external one has to be routable from wherever players actually are, and a
    private address there is only ever right on a LAN-only server.
    """
    local = local_addresses()
    out = []
    for entry in entries:
        realm = entry["realm"]
        rid, iid = realm["id"], entry["id"]
        external = (realm.get("address") or "").strip()
        internal = (realm.get("local_address") or "").strip()
        numeric = re.compile(r"\d+\.\d+\.\d+\.\d+")

        # the LAN-facing one has to be an address this host answers on
        if local and numeric.fullmatch(internal):
            if internal.startswith("127."):
                out.append(f"realm {rid} ({iid}) hands local clients {internal}, "
                           "which only reaches a client running on this machine")
            elif internal not in local:
                out.append(
                    f"realm {rid} ({iid}) hands local clients {internal}, which is "
                    f"not an address this host has ({', '.join(sorted(local))}). "
                    "They will log in, see the realm, and fail to connect.")

        # the outward-facing one only has to be routable from outside
        if numeric.fullmatch(external) and is_private_v4(external):
            if external == internal:
                out.append(
                    f"realm {rid} ({iid}) uses the same private address "
                    f"{external} for both local and outside clients, so anyone "
                    "connecting over the internet is handed an address that "
                    "cannot be routed to. They log in, then stall at the realm "
                    "list. Set the realm's address to a public IP or hostname "
                    "and leave local_address on the LAN one.")
            elif local and external not in local:
                out.append(
                    f"realm {rid} ({iid}) advertises {external} to outside "
                    f"clients, which is a private address this host does not "
                    "even have")
    return out


def realm_context() -> dict:
    """Shared by the preview and the apply step.

    Holds the *real* values, password included - callers that show it to a
    human must run everything through redact() first.
    """
    cfg = load_config()
    raw = load_raw_config()
    sec = load_secrets()
    auth = realms.auth_settings(raw)
    instances = list(cfg["instances"].values())
    if not auth["owner"] and instances:
        auth["owner"] = instances[0]["id"]

    default_address = raw.get("realm_address") or "127.0.0.1"
    entries = []
    for index, inst in enumerate(instances):
        realm = realms.realm_settings(inst, index, default_address)
        realm.pop("db_passwords", None)     # never echo a secret back
        entries.append({
            "id": inst["id"],
            "label": inst["label"],
            "realm": realm,
            "declared": bool(inst.get("realm")),
            # a fork may add database pools of its own - the playerbots core
            # has a fourth - and each needs its own database per realm
            "extra_pools": realms.extra_pools(inst, realm),
            "masks": realms.updater_masks(inst),
        })

    creds_by_instance = {}
    desired = {}
    for entry in entries:
        inst = cfg["instances"][entry["id"]]
        creds = realms.resolve_creds(auth, sec, inst, entry["extra_pools"])
        creds_by_instance[entry["id"]] = creds
        is_owner = entry["id"] == auth["owner"]
        totp = str(sec.get("totp_master_secret") or "")
        wanted = {
            "worldserver.conf": realms.desired_worldserver(inst, entry["realm"], auth, creds, totp),
            "dbimport.conf": realms.desired_dbimport(inst, entry["realm"], auth, creds, is_owner),
        }
        if is_owner:
            wanted["authserver.conf"] = realms.desired_authserver(inst, auth, creds, totp)
        for pool in entry["extra_pools"]:
            wanted.setdefault(pool["file"], {}).update(
                realms.desired_module_conf(inst, entry["realm"], auth, creds, pool))
        desired[entry["id"]] = wanted

    conflicts = realms.find_conflicts(entries)
    missing = [pool for pool in realms.POOLS
               if not any(realms.pool_password(sec, pool, e["id"]) for e in entries)
               and not realms.pool_password(sec, pool)]
    if missing:
        conflicts.append(
            "no password set for the "
            + ", ".join(realms.POOL_CONF_KEY[p] for p in missing)
            + " account" + ("s" if len(missing) > 1 else "")
            + " - set them under Config > Database")
    for pool in realms.POOLS:
        if not realms.pool_user(auth, pool):
            conflicts.append(f"no user set for {realms.POOL_CONF_KEY[pool]}")
    portal = realms.portal_grant(auth, sec)
    if auth["portal"]["user"] and not portal:
        conflicts.append("no password set for the portal database account - add "
                         "db_passwords.portal to secrets.json")
    conflicts += realms.password_conflicts(
        realms.account_grants(auth, entries, creds_by_instance, portal))

    return {"cfg": cfg, "raw": raw, "sec": sec, "auth": auth, "entries": entries,
            "desired": desired, "conflicts": conflicts, "address": default_address,
            "creds": creds_by_instance, "portal": portal,
            "masks": mask_values(sec, raw)}


def build_realm_plan() -> dict:
    """The whole intended layout, plus exactly what applying it would change.

    Reads only - nothing here writes a file or touches MySQL.
    """
    ctx = realm_context()
    cfg, sec, auth, entries = ctx["cfg"], ctx["sec"], ctx["auth"], ctx["entries"]
    masks = ctx["masks"]
    default_address = ctx["address"]

    plan = []
    for entry in entries:
        inst = cfg["instances"][entry["id"]]
        is_owner = entry["id"] == auth["owner"]
        etc = Path(inst["install"]) / "etc"
        wanted = ctx["desired"][entry["id"]]

        files = []
        for name, desired in wanted.items():
            path = etc / name
            changes = realms.plan_conf(path, desired) if path.is_file() else [
                {"key": k, "old": None, "new": realms.format_value(k, v), "action": "missing"}
                for k, v in desired.items()
            ]
            files.append({
                "name": name,
                "path": str(path),
                "exists": path.is_file(),
                "changes": [{**c, "new": redact(c["new"], masks),
                             "old": redact(c["old"], masks) if c["old"] is not None else None}
                            for c in changes],
                "pending": sum(1 for c in changes if c["action"] != "same"),
            })
        plan.append({**entry, "is_auth_owner": is_owner, "files": files,
                     "pending": sum(f["pending"] for f in files),
                     "databases": realms.instance_databases(auth, entry, inst),
                     "extra_pools": entry["extra_pools"],
                     "updater_mask": entry["masks"]["world"],
                     "create_sql": redact(
                         realms.create_sql(auth, [entry],
                                           {entry["id"]: ctx["creds"][entry["id"]]},
                                           portal=ctx["portal"]),
                         masks)})

    conflicts = (ctx["conflicts"] + address_warnings(entries)
                 + realmlist_drift(ctx, entries))

    return {
        "auth": auth,
        "instances": plan,
        "conflicts": conflicts,
        "local_addresses": sorted(local_addresses()),
        "realm_address": default_address,
        "secrets": secrets_status(sec),
        "mysql": mysql_available(),
        "accounts": [
            {"user": user, "databases": databases,
             "has_password": bool(password)}
            for (user, password), databases
            in realms.account_grants(auth, entries, ctx["creds"],
                                     ctx["portal"]).items()
        ],
        "pools": {pool: {"user": realms.pool_user(auth, pool),
                         "key": realms.POOL_CONF_KEY[pool],
                         "has_password": bool(realms.pool_password(sec, pool))}
                  for pool in realms.POOLS},
        "sql": {
            "create": redact(realms.create_sql(auth, entries, ctx["creds"],
                                               portal=ctx["portal"]), masks),
            "databases": realms.create_databases_sql(auth, entries, ctx["portal"]),
            "grants": redact(realms.grant_sql(auth, entries, ctx["creds"],
                                              portal=ctx["portal"]), masks),
            "realmlist": realms.realmlist_sql(auth, entries),
            "prune": realms.prune_sql(auth, entries),
            "reset_flags": realms.reset_flags_sql(entries),
        },
        "notes": [
            "Each *DatabaseInfo line gets its own account: the login account for the "
            "shared auth database, and per-realm world and characters accounts that "
            "are granted only that realm's two databases.",
            "Every worldserver gets Updates.EnableDatabases = 6 (world + characters). "
            f"Only {auth['owner'] or 'the auth owner'} keeps bit 1, so exactly one "
            "process migrates the shared auth database.",
            "RealmID must equal the realmlist id the client picked, or the worldserver "
            "drops the session on connect.",
            "The realmlist row has to exist before a worldserver's first start — a "
            "missing row boots it with an empty realm name instead of failing.",
            "DataDir is written absolute: it is otherwise resolved against the "
            "process working directory and cannot be fixed by a config reload.",
        ],
    }


# --------------------------------------------------------------------------
# running servers
# --------------------------------------------------------------------------

# Handles for servers we started in this process. Purely an optimisation: it
# gets us an exit code and reaps the child. Everything still works after a
# restart of the panel, from the state file and /proc.
SERVICE_HANDLES: dict[str, subprocess.Popen] = {}
SERVICE_LOCK = threading.Lock()


class Shared:
    """A short-lived result that concurrent requests compute once and share.

    The dashboard polls /api/state and /api/services from every open tab. Both
    are expensive (hundreds of git calls, a walk of /proc), and when they were
    recomputed per request, a second tab or one slow poll was enough for the
    requests to overlap, contend for the interpreter lock and take a minute
    each. Here the first caller computes while the others wait for that same
    answer, and it is reused for `ttl` seconds.

    invalidate() never blocks: a result that was already being computed when
    it was called is handed to the callers waiting for it but not kept.
    """

    def __init__(self, ttl: float):
        self.ttl = ttl
        self._lock = threading.Lock()
        self._value = None
        self._at = 0.0
        self._have = False
        self._gen = 0

    def get(self, compute):
        with self._lock:
            if self._have and time.monotonic() - self._at < self.ttl:
                return self._value
            gen = self._gen
            value = compute()
            self._value, self._at = value, time.monotonic()
            self._have = gen == self._gen
            return value

    def invalidate(self) -> None:
        self._gen += 1
        self._have = False


# The poll interval is 15 s; these only need to outlive a burst of tabs asking
# at once. Anything that changes what they describe calls invalidate_status().
INSTANCES_SHARED = Shared(10.0)
SERVICES_SHARED = Shared(2.0)


def invalidate_status() -> None:
    INSTANCES_SHARED.invalidate()
    SERVICES_SHARED.invalidate()


def instances_state_shared(cfg: dict) -> list[dict]:
    return INSTANCES_SHARED.get(
        lambda: [instance_state(i, n) for n, i in enumerate(cfg["instances"].values())])


def services_payload_shared() -> dict:
    return SERVICES_SHARED.get(
        lambda: {"services": service_status_all(), "portal": portal_card_status()})


def service_status_all() -> list[dict]:
    specs = service_specs()
    procs = services.proc_table()      # one walk of /proc for the whole request
    # Work out every pid the panel accounts for *before* looking for strays,
    # otherwise each running server is reported as a stray on the other cards.
    managed = set()
    for sp in specs:
        saved = services.read_state(sp)
        pid = saved.get("pid")
        if pid and services._alive(int(pid), sp["binary"], saved.get("started")):
            managed |= services.owned_pids(sp, int(pid))
            continue
        found = services.find_by_spec(sp, procs)
        if found:
            managed |= services.owned_pids(sp, found)

    out = []
    for sp in specs:
        handle = SERVICE_HANDLES.get(sp["key"])
        st = services.status(sp, handle, read_conf=realms.read_conf,
                             managed_pids=managed, procs=procs)
        try:
            cfg = load_config()
            raw = load_raw_config()
            auth = realms.auth_settings(raw)
            if sp["kind"] == "auth":
                st["auth_owner"] = auth["owner"]
                st["auth_db"] = auth["auth_db"]
                st["realms_expected"] = len(cfg["instances"])
            else:
                index = list(cfg["instances"]).index(sp["instance"])
                r = realms.realm_settings(
                    cfg["instances"][sp["instance"]], index,
                    raw.get("realm_address") or "127.0.0.1")
                st["realm_id"] = r["id"]
                st["realm_name"] = r["name"]
                st["data_dir"] = r["data_dir"]
                st["data_dir_ready"] = any(
                    (Path(r["data_dir"]) / sub).is_dir()
                    for sub in ("maps", "dbc"))
        except (ConfigError, ValueError):
            pass
        out.append(st)

    # Two servers configured for one port is a runtime failure waiting to
    # happen: whichever starts second cannot bind. It is the normal state of a
    # fresh multi-realm setup, before the realm config has been applied, so it
    # is worth naming rather than leaving to be discovered.
    by_port: dict[int, list[str]] = {}
    for st in out:
        by_port.setdefault(st["port"], []).append(st["key"])
    for st in out:
        others = [k for k in by_port[st["port"]] if k != st["key"]]
        st["port_clash"] = others
    return out


def find_service(key: str) -> dict | None:
    for sp in service_specs():
        if sp["key"] == key:
            return sp
    return None


# --------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, inst: dict, steps: list[str], opts: dict):
        self.id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.instance = inst
        self.instance_id = inst["id"]
        self.steps = steps
        self.opts = opts
        self.status = "queued"
        self.created = now_iso()
        self.started = None
        self.finished = None
        self.current = None
        self.progress = None
        self.error = ""
        self.step_status = {s: "pending" for s in steps}
        self.lines: list[str] = []
        self.cv = threading.Condition()
        self.cancel_requested = False
        self.proc: subprocess.Popen | None = None
        self.log_path = LOG_DIR / f"{self.id}.log"
        self._fh = None

    # -- output -----------------------------------------------------------
    def emit(self, text: str = "") -> None:
        for raw in str(text).splitlines() or [""]:
            line = ANSI_RE.sub("", raw.rstrip())
            m = PROGRESS_RE.match(line)
            if m:
                self.progress = min(100, int(m.group(1)))
            with self.cv:
                self.lines.append(line)
                if len(self.lines) > MAX_MEMORY_LINES:
                    del self.lines[: len(self.lines) - MAX_MEMORY_LINES]
                self.cv.notify_all()
            if self._fh:
                self._fh.write(line + "\n")
        if self._fh:
            self._fh.flush()

    def banner(self, text: str) -> None:
        self.emit("")
        self.emit("=" * 72)
        self.emit(text)
        self.emit("=" * 72)

    def wait_for_lines(self, index: int, timeout: float) -> None:
        with self.cv:
            if len(self.lines) > index or self.status in ("success", "failed", "cancelled"):
                return
            self.cv.wait(timeout)

    # -- command execution ------------------------------------------------
    def run(self, argv: list[str], cwd=None) -> int:
        if self.cancel_requested:
            raise Cancelled()
        self.emit(f"$ {' '.join(argv)}" + (f"   (in {cwd})" if cwd else ""))
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, errors="replace",
                start_new_session=True, env=child_env(),
            )
        except OSError as exc:
            self.emit(f"failed to start: {exc}")
            return 127
        self.proc = proc
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                self.emit(line.rstrip("\n"))
        finally:
            rc = proc.wait()
            self.proc = None
        if self.cancel_requested:
            raise Cancelled()
        if rc != 0:
            self.emit(f"-- exit code {rc}")
        return rc

    def capture(self, argv, cwd=None):
        if self.cancel_requested:
            raise Cancelled()
        return capture(argv, cwd=cwd)

    def kill(self) -> None:
        self.cancel_requested = True
        proc = self.proc
        if proc and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                return
            for _ in range(50):
                if proc.poll() is not None:
                    return
                time.sleep(0.1)
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    # -- summary ----------------------------------------------------------
    def summary(self) -> dict:
        return {
            "id": self.id,
            "instance": self.instance_id,
            "label": self.instance.get("label", self.instance_id),
            "steps": self.steps,
            "step_status": self.step_status,
            "status": self.status,
            "created": self.created,
            "started": self.started,
            "finished": self.finished,
            "current": self.current,
            "progress": self.progress,
            "error": self.error,
            "opts": {k: v for k, v in self.opts.items() if k != "_"},
            "lines": len(self.lines),
        }


# -- local patches ---------------------------------------------------------
#
# An install can carry fixes that are in no remote yet: a core patch waiting on
# an upstream PR, a generated SQL file that belongs to this server's client
# patch. The files live in patches/ with a catalog describing them; each
# install lists the ones it wants ("patches") and a build step puts them in, so
# a pull that resets the tree no longer means re-applying them by hand - which
# is how a realm ran without its crash fixes for a week.

PATCH_SUFFIXES = (".patch", ".diff")


def patch_entry_errors(entries) -> list[str]:
    """What is wrong with an install's 'patches' list, as written in the config."""
    if entries is None:
        return []
    if not isinstance(entries, list):
        return ["'patches' must be a list"]
    errors = []
    for n, entry in enumerate(entries, 1):
        if isinstance(entry, str):
            entry = {"file": entry}
        if not isinstance(entry, dict):
            errors.append(f"patch #{n} must be a file name or an object")
            continue
        errors += _patch_fields_errors(entry, f"patch #{n}")
    return errors


def _patch_fields_errors(entry: dict, where: str) -> list[str]:
    file = entry.get("file")
    if not isinstance(file, str) or not file.strip():
        return [f"{where} needs a 'file'"]
    errors = []
    for key in ("module", "to"):
        if key in entry and not isinstance(entry[key], str):
            errors.append(f"patch '{file}': '{key}' must be a string")
    if "replaces" in entry and not _is_str_list(entry["replaces"]):
        errors.append(f"patch '{file}': 'replaces' must be a list of patch files")
    elif entry.get("replaces") and entry.get("to"):
        errors.append(f"patch '{file}': 'replaces' is for diffs, not for a copied file")
    mod = entry.get("module") or ""
    if isinstance(mod, str) and ("/" in mod or mod.startswith(".")):
        errors.append(f"patch '{file}': module is a directory name under modules/")
    to = entry.get("to") or ""
    if isinstance(to, str) and to and (Path(to).is_absolute() or ".." in Path(to).parts):
        errors.append(f"patch '{file}': 'to' is a path inside the repository, "
                      "relative to its root")
    return errors


def patches_dir() -> Path:
    raw = load_raw_config().get("patches_dir")
    return Path(raw) if isinstance(raw, str) and raw else APP_DIR / "patches"


def patch_catalog() -> tuple[list[dict], list[str]]:
    """Every patch on offer, and what is wrong with the catalog file.

    patches/catalog.json says what each file is and where it goes. A .patch or
    .diff dropped into the folder without an entry is still offered, as a diff
    for the core, so adding one is: save the file, tick it.
    """
    base = patches_dir()
    entries, problems = [], []
    path = base / "catalog.json"
    if path.is_file():
        try:
            listed = json.loads(path.read_text())
            if not isinstance(listed, list):
                raise ValueError("the top level must be a list")
        except (OSError, ValueError) as exc:
            problems.append(f"{path}: {exc}")
            listed = []
        for n, entry in enumerate(listed, 1):
            if not isinstance(entry, dict):
                problems.append(f"catalog.json: entry #{n} must be an object")
                continue
            bad = _patch_fields_errors(entry, f"catalog.json: entry #{n}")
            if bad:
                problems += bad
            else:
                entries.append(dict(entry))
    known = {e["file"] for e in entries}
    superseded = {f for e in entries for f in e.get("replaces") or []}
    if base.is_dir():
        for child in sorted(base.iterdir()):
            if (child.is_file() and child.suffix in PATCH_SUFFIXES
                    and child.name not in known and child.name not in superseded):
                entries.append({"file": child.name, "unlisted": True})
    return entries, problems


def _resolve_patch(inst: dict, entry: dict, selected: bool) -> dict:
    base = patches_dir()
    file = Path(entry["file"])
    src = file if file.is_absolute() else base / file
    mod = entry.get("module") or ""
    repo = Path(inst["source"]) / "modules" / mod if mod else Path(inst["source"])
    to = entry.get("to") or ""
    older = [Path(f) if Path(f).is_absolute() else base / f
             for f in entry.get("replaces") or []]
    return {
        "file": entry["file"], "name": file.name, "src": src, "repo": repo, "module": mod,
        "target": mod or "core", "kind": "copy" if to else "diff", "to": to,
        "dest": repo / to if to else None, "replaces": older, "selected": selected,
        "title": entry.get("title") or file.name,
        "description": entry.get("description") or "",
        "unlisted": bool(entry.get("unlisted")),
    }


def all_patches(inst: dict) -> list[dict]:
    """Every patch on offer for this install, each marked selected or not.

    An install's "patches" list names catalog files. An entry may also be a
    whole object (file, module, to, replaces) for a patch only that install
    has; it is then listed after the catalog's.

    A patch is either a diff (`git apply` in the core checkout, or in a
    module's when `module` is set) or, with `to`, a whole file copied to that
    path in the repository - for generated files, where a diff against whatever
    upstream ships today would stop applying the day upstream regenerates it.
    `replaces` names earlier revisions of a diff: a tree that still carries one
    is recognised ("outdated") and moved to the current revision.
    """
    catalog, _ = patch_catalog()
    by_file = {e["file"]: e for e in catalog}
    chosen, inline = [], []
    for entry in inst.get("patches") or []:
        if isinstance(entry, str):
            chosen.append(entry)
            if entry not in by_file:
                inline.append({"file": entry})
        else:
            chosen.append(entry["file"])
            inline.append(entry)
    inline_files = {e["file"] for e in inline}
    out = [_resolve_patch(inst, e, e["file"] in chosen) for e in catalog
           if not e.get("hidden") and e["file"] not in inline_files]
    out += [_resolve_patch(inst, e, True) for e in inline]
    return out


def resolved_patches(inst: dict) -> list[dict]:
    """The patches this install has selected."""
    return [p for p in all_patches(inst) if p["selected"]]


def older_revision(patch: dict):
    """The earlier revision of this diff the tree carries, if any."""
    for old in patch["replaces"]:
        if old.is_file() and capture(["git", "apply", "--reverse", "--check", str(old)],
                                     cwd=patch["repo"])[0] == 0:
            return old
    return None


def patch_state(patch: dict) -> str:
    """Where one patch stands in its checkout.

    missing    the patch file is not there
    norepo     the checkout it is for is not there (a module this install lacks)
    upstream   its content is in the committed source: nothing local to keep
    applied    in the tree as a local change
    outdated   the tree has an earlier revision of it
    pending    not in the tree, and applies
    conflict   not in the tree, and does not apply to this version
    """
    if not patch["src"].is_file():
        return "missing"
    repo = patch["repo"]
    if not (repo / ".git").exists():
        return "norepo"
    if patch["kind"] == "copy":
        try:
            same = patch["dest"].is_file() and \
                patch["dest"].read_bytes() == patch["src"].read_bytes()
        except OSError:
            same = False
        if not same:
            return "pending"
        # our copy, with nothing to show against HEAD, is what upstream ships
        rc = capture(["git", "diff", "--quiet", "HEAD", "--", patch["to"]], cwd=repo)[0]
        tracked = capture(["git", "ls-files", "--", patch["to"]], cwd=repo)[1]
        return "upstream" if rc == 0 and tracked else "applied"
    src = str(patch["src"])
    # Against the index first: a patch that reverses cleanly there is in the
    # committed source. Taking that "out" before a pull would delete upstream's
    # own code, so it must never be mistaken for a local change.
    if capture(["git", "apply", "--reverse", "--check", "--cached", src], cwd=repo)[0] == 0:
        return "upstream"
    if capture(["git", "apply", "--reverse", "--check", src], cwd=repo)[0] == 0:
        return "applied"
    if older_revision(patch):
        return "outdated"
    if capture(["git", "apply", "--check", src], cwd=repo)[0] == 0:
        return "pending"
    return "conflict"


def _take_out(job: Job, patch: dict, state: str, why: str) -> int:
    """Undo what one patch put in its checkout. Only ever its own change."""
    repo = patch["repo"]
    if state == "outdated":
        old = older_revision(patch)
        job.emit(f"taking out {old.name}, an earlier revision of {patch['name']} ({why})")
        return job.run(["git", "apply", "--reverse", str(old)], cwd=repo)
    if patch["kind"] == "diff":
        job.emit(f"taking out local patch {patch['name']} ({why})")
        return job.run(["git", "apply", "--reverse", str(patch["src"])], cwd=repo)
    rc, tracked, _ = job.capture(["git", "ls-files", "--", patch["to"]], cwd=repo)
    if rc == 0 and tracked:
        job.emit(f"restoring {patch['to']} ({why})")
        return job.run(["git", "checkout", "--", patch["to"]], cwd=repo)
    job.emit(f"removing {patch['to']} ({why})")
    try:
        patch["dest"].unlink()
    except OSError as exc:
        job.emit(f"ERROR: {exc}")
        return 1
    return 0


def unapply_patches(job: Job, repo: Path) -> None:
    """Take the local patches back out of one checkout before a pull.

    Selected or not: a patch that was deselected but is still in the tree
    would block the checkout just the same. Anything else that was modified
    stays, and the pull's own check decides about it.
    """
    for patch in all_patches(job.instance):
        if patch["repo"] != repo:
            continue
        state = patch_state(patch)
        if state in ("applied", "outdated"):
            _take_out(job, patch, state,
                      "the patch step puts it back" if patch["selected"]
                      else "it is no longer selected for this installation")


def warn_unpatched(job: Job) -> None:
    pending = [p for p in resolved_patches(job.instance)
               if patch_state(p) not in ("applied", "upstream")]
    if not pending:
        return
    job.emit("WARNING: this install has local patches selected that are NOT in the tree:")
    for patch in pending:
        job.emit(f"    {patch['name']}  ({patch['target']})")
    job.emit("         This build goes ahead without them. Run it with the "
             "'Apply patches' step to put them in.")
    job.emit("")


def do_patch(job: Job) -> int:
    patches = all_patches(job.instance)
    _, problems = patch_catalog()
    for line in problems:
        job.emit(f"WARNING: {line}")
    job.emit(f"patches from {patches_dir()}")
    failed = 0

    # first, whatever is in the tree but no longer selected
    for patch in patches:
        if patch["selected"]:
            continue
        state = patch_state(patch)
        if state in ("applied", "outdated"):
            if _take_out(job, patch, state, "not selected for this installation"):
                failed += 1

    chosen = [p for p in patches if p["selected"]]
    if not chosen:
        job.emit("no patches selected for this installation - nothing to apply")
    for patch in chosen:
        label = f"{patch['name']}  ({patch['target']})"
        state = patch_state(patch)
        if state == "missing":
            job.emit(f"ERROR: {label}: {patch['src']} does not exist")
            failed += 1
        elif state == "norepo":
            job.emit(f"ERROR: {label}: {patch['repo']} is not a git checkout")
            failed += 1
        elif state == "applied":
            job.emit(f"{label}: already applied, skipped")
        elif state == "upstream":
            job.emit(f"{label}: the source already has this - nothing to apply. "
                     "It can be deselected.")
        elif patch["kind"] == "copy":
            dest = patch["dest"]
            if not dest.parent.is_dir():
                job.emit(f"ERROR: {label}: {dest.parent} does not exist")
                failed += 1
                continue
            job.emit(f"{label}: copying over {patch['to']}")
            try:
                shutil.copyfile(patch["src"], dest)
            except OSError as exc:
                job.emit(f"ERROR: {exc}")
                failed += 1
        elif state == "pending":
            job.emit(f"{label}: applying")
            if job.run(["git", "apply", str(patch["src"])], cwd=patch["repo"]):
                failed += 1
        elif state == "outdated":
            old = older_revision(patch)
            job.emit(f"{label}: the tree has the earlier revision {old.name}, replacing it")
            if job.run(["git", "apply", "--reverse", str(old)], cwd=patch["repo"]):
                failed += 1
            elif job.run(["git", "apply", str(patch["src"])], cwd=patch["repo"]):
                # never leave the fix missing: the old revision goes back
                job.emit(f"       the current revision does not apply - putting {old.name} back")
                job.run(["git", "apply", str(old)], cwd=patch["repo"])
                failed += 1
        else:
            # Neither applies nor is already there: the code under it moved.
            # Nothing is forced in - a half-applied fix with conflict markers
            # is worse than a build that stops and says so.
            job.emit(f"ERROR: {label}: does not apply to this version of the source,")
            job.emit("       and is not already in it. git says:")
            _, _, err = job.capture(["git", "apply", "--check", str(patch["src"])],
                                    cwd=patch["repo"])
            for line in (err or "").splitlines()[:12]:
                job.emit("           " + line)
            job.emit("       Regenerate the patch against this version, or deselect it")
            job.emit("       for this installation if upstream has the fix now.")
            failed += 1
    if failed:
        job.emit("")
        job.emit(f"{failed} patch(es) failed - stopping before the build so it cannot")
        job.emit("go out without them")
        return 1
    return 0


def patch_listing(inst: dict) -> dict:
    """What the Patches dialog shows for one install."""
    _, problems = patch_catalog()
    rows = []
    for patch in all_patches(inst):
        rows.append({
            "file": patch["file"], "name": patch["name"], "title": patch["title"],
            "description": patch["description"], "target": patch["target"],
            "kind": patch["kind"], "to": patch["to"], "selected": patch["selected"],
            "unlisted": patch["unlisted"], "state": patch_state(patch),
        })
    return {"instance": inst["id"], "dir": str(patches_dir()), "patches": rows,
            "problems": problems}


def save_patch_selection(instance_id: str, files: list[str]) -> list[str]:
    """Write one install's selection into instances.json. Returns errors."""
    raw = load_raw_config()
    item = next((i for i in raw.get("instances", []) if i.get("id") == instance_id), None)
    if item is None:
        return ["unknown instance"]
    catalog, _ = patch_catalog()
    offered = {e["file"] for e in catalog if not e.get("hidden")}
    # an install's own object entries are kept as written while still selected
    own = {e["file"]: e for e in item.get("patches") or [] if isinstance(e, dict)}
    unknown = [f for f in files if f not in offered and f not in own]
    if unknown:
        return [f"not a patch on offer: {', '.join(unknown)}"]
    order = [e["file"] for e in catalog] + list(own)
    picked = sorted(dict.fromkeys(files), key=order.index)
    item["patches"] = [own.get(f, f) if f not in offered else f for f in picked]
    if not item["patches"]:
        item.pop("patches")
    return save_config_text(json.dumps(raw))


# -- the five steps --------------------------------------------------------


def do_pull(job: Job) -> int:
    inst = job.instance
    ref = (job.opts.get("ref") or "").strip()
    discard = bool(job.opts.get("discard_local"))

    targets = [
        {
            "name": "core",
            "path": Path(inst["source"]),
            "repo": inst.get("repo", ""),
            "branch": inst.get("branch", "master"),
            "ref": ref,
        }
    ]
    mods = resolved_modules(inst)
    for mod in mods:
        targets.append(
            {
                "name": mod["name"],
                "path": module_path(inst, mod),
                "repo": mod.get("repo", ""),
                # a declared module is pinned to its configured branch; a
                # discovered one is kept on whatever branch it is already on
                "branch": mod.get("branch") or "",
                "declared": mod.get("declared", False),
                "ref": (job.opts.get("module_refs") or {}).get(mod["name"], "").strip(),
            }
        )
    found = [m["name"] for m in mods if not m.get("declared")]
    if found:
        job.emit(f"discovered in modules/ (not in instances.json): {', '.join(found)}")
    if discard and inst.get("patches") and "patch" not in job.steps:
        job.emit("WARNING: 'discard local changes' also removes this install's local "
                 "patches, and the")
        job.emit("         'Apply patches' step is not part of this run, so nothing "
                 "puts them back.")

    for t in targets:
        path, name = t["path"], t["name"]
        job.emit("")
        job.emit(f"--- {name}: {path}")

        if not (path / ".git").exists():
            if not t["repo"]:
                if t.get("declared", True):
                    job.emit(
                        f"ERROR: {path} is not a git checkout and no repo url is configured"
                    )
                    return 1
                # a module dropped in by hand rather than cloned: leave it be
                job.emit("not a git checkout - nothing to pull, skipping")
                continue
            # git clone refuses a non-empty destination; say why in our own words
            # rather than leaving the user with git's terse version
            if path.is_dir() and any(path.iterdir()):
                job.emit(f"ERROR: {path} already has files in it but is not a git")
                job.emit("       checkout, so it cannot be cloned into. Either remove it and")
                job.emit(f"       re-run, or drop the 'repo' url so '{name}' is left alone.")
                return 1
            job.emit(f"not a checkout yet - cloning {t['repo']} ({t['branch'] or 'default branch'})")
            path.parent.mkdir(parents=True, exist_ok=True)
            clone = ["git", "clone"]
            if t["branch"]:
                clone += ["--branch", t["branch"]]
            rc = job.run(clone + [t["repo"], str(path)])
            if rc:
                # "Remote branch X not found" is nearly always a repository
                # whose default branch is not the one that was guessed, so say
                # what it does have rather than leaving git's bare message.
                probe = probe_remote(t["repo"])
                if probe.get("branches"):
                    job.emit("")
                    job.emit(f"{t['repo']} has no branch {t['branch']!r}. It offers:")
                    for name in probe["branches"]:
                        mark = "  (default)" if name == probe.get("default_branch") else ""
                        job.emit(f"    {name}{mark}")
                    job.emit("")
                    job.emit(f"Set this module's branch to {probe.get('default_branch')!r} "
                             "under Config > Installations, or leave it blank to take "
                             "whatever the repository's default is.")
                return rc
        else:
            if "patch" in job.steps and not discard:
                unapply_patches(job, path)
            rc, dirty, _ = job.capture(["git", "status", "--porcelain"], cwd=path)
            if dirty:
                # An untracked file is not at risk: checkout and reset --hard
                # both leave it alone, and only `clean -fd` deletes it. Treating
                # it as a blocking change stops a pull for no reason - and worse,
                # points the user at the one option that would destroy it.
                lines = [l for l in dirty.splitlines() if l.strip()]
                untracked = [l for l in lines if l.startswith("??")]
                changed = [l for l in lines if not l.startswith("??")]

                if untracked:
                    job.emit(f"{len(untracked)} untracked file(s) here, left as they are:")
                    for line in untracked[:20]:
                        job.emit("    " + line[3:])
                    if len(untracked) > 20:
                        job.emit(f"    ... and {len(untracked) - 20} more")

                if changed:
                    job.emit("tracked files have been modified:")
                    for line in changed[:40]:
                        job.emit("    " + line)
                    if not discard:
                        job.emit("")
                        job.emit("ERROR: these would be overwritten by the checkout, so the")
                        job.emit("       pull stops here. Commit or stash them, or re-run with")
                        job.emit("       'discard local changes' ticked.")
                        if all_patches(inst) and "patch" not in job.steps:
                            job.emit("       If these are this install's local patches, re-run")
                            job.emit("       with the 'Apply patches' step: the pull then takes")
                            job.emit("       them out itself and the step puts them back.")
                        if untracked:
                            job.emit("       Note that ticking it also runs 'git clean -fd',")
                            job.emit("       which deletes the untracked files listed above.")
                        return 1

                if discard and (changed or untracked):
                    job.emit("discarding local changes (git reset --hard && git clean -fd)")
                    rc, removal, _ = job.capture(["git", "clean", "-fdn"], cwd=path)
                    for line in (removal or "").splitlines()[:40]:
                        job.emit("    " + line)
                    if job.run(["git", "reset", "--hard"], cwd=path):
                        return 1
                    if job.run(["git", "clean", "-fd"], cwd=path):
                        return 1

            if job.run(["git", "fetch", "--prune", "--tags", "origin"], cwd=path):
                return 1

        want = t["ref"] or t["branch"]
        if not want:
            # Nothing was declared and nothing was asked for, so what "pull"
            # means depends on where the checkout actually sits. A discovered
            # module is usually on its default branch tracking origin, and
            # fetching without advancing it is a pull that quietly does
            # nothing - the panel then keeps reporting commits behind straight
            # after a pull, which is exactly as confusing as it sounds. Only a
            # detached HEAD, or a branch tracking nothing, is genuinely
            # ambiguous enough to leave alone.
            rc, branch, _ = job.capture(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
            detached = rc != 0 or branch == "HEAD"
            upstream = ""
            if not detached:
                rc, upstream, _ = job.capture(
                    ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name",
                     "@{upstream}"], cwd=path)
                if rc != 0:
                    upstream = ""

            if detached or not upstream:
                rc, at, _ = job.capture(
                    ["git", "log", "-1", "--format=%h  %cI  %s"], cwd=path)
                job.emit("detached HEAD, no branch configured - fetched, left as is"
                         if detached else
                         f"on branch {branch}, which tracks no remote - "
                         "fetched, left as is")
                job.emit(f"still at: {at}")
                job.emit("give it a branch in instances.json, or a version in "
                         "the run dialog")
                continue

            rc, counts, _ = job.capture(
                ["git", "rev-list", "--left-right", "--count",
                 f"{upstream}...HEAD"], cwd=path)
            behind = ahead = 0
            if rc == 0:
                parts = (counts or "").split()
                if len(parts) == 2:
                    behind, ahead = int(parts[0]), int(parts[1])

            if ahead:
                rc, at, _ = job.capture(
                    ["git", "log", "-1", "--format=%h  %cI  %s"], cwd=path)
                job.emit(f"{branch} has {ahead} commit(s) of its own that "
                         f"{upstream} does not, so it is not fast-forwardable")
                job.emit(f"still at: {at}")
                job.emit("push or drop those commits, or tick discard local "
                         "changes, to move it")
                continue
            if not behind:
                job.emit(f"already up to date with {upstream}")
            else:
                job.emit(f"fast-forwarding {branch} {behind} commit(s) to {upstream}")
                if job.run(["git", "merge", "--ff-only", upstream], cwd=path):
                    return 1
        else:
            rc, _, _ = job.capture(
                ["git", "rev-parse", "--verify", "--quiet",
                 f"refs/remotes/origin/{want}"],
                cwd=path,
            )
            if rc == 0:
                job.emit(f"checking out branch {want} at origin/{want}")
                if job.run(["git", "checkout", "-B", want, f"origin/{want}"], cwd=path):
                    return 1
            else:
                rc, _, _ = job.capture(
                    ["git", "rev-parse", "--verify", "--quiet", f"{want}^{{commit}}"],
                    cwd=path,
                )
                if rc != 0:
                    job.emit(f"ERROR: cannot resolve '{want}' to a branch, tag "
                             "or commit")
                    return 1
                job.emit(f"checking out {want} (detached)")
                if job.run(["git", "checkout", "--detach", want], cwd=path):
                    return 1

        if (path / ".gitmodules").is_file():
            if job.run(["git", "submodule", "update", "--init", "--recursive"], cwd=path):
                return 1

        rc, at, _ = job.capture(["git", "log", "-1", "--format=%h  %cI  %s"], cwd=path)
        job.emit(f"now at: {at}")
    return 0


def do_clean(job: Job) -> int:
    inst = job.instance
    build = Path(inst["build"])
    try:
        validate_instance(inst)  # re-check right before the destructive bit
    except ConfigError as exc:
        job.emit(f"ERROR: {exc}")
        return 1
    if not build.exists():
        job.emit(f"{build} does not exist - nothing to wipe")
    else:
        size = dir_size(build, max_age=0)
        job.emit(f"removing {build} ({human(size)})")
        try:
            shutil.rmtree(build)
        except OSError as exc:
            job.emit(f"ERROR: {exc}")
            return 1
        _size_cache.pop(str(build), None)
    build.mkdir(parents=True, exist_ok=True)
    job.emit(f"created empty {build}")
    return 0


def cmake_argv(inst: dict) -> list[str]:
    return (
        [
            "cmake",
            "-S", inst["source"],
            "-B", inst["build"],
            f"-DCMAKE_INSTALL_PREFIX={inst['install']}",
            f"-DCMAKE_C_COMPILER={inst['cc']}",
            f"-DCMAKE_CXX_COMPILER={inst['cxx']}",
        ]
        + inst["cmake_args"]
        + inst["cmake_extra"]
    )


def do_cmake(job: Job) -> int:
    inst = job.instance
    src = Path(inst["source"])
    if not (src / "CMakeLists.txt").is_file():
        job.emit(f"ERROR: no CMakeLists.txt in {src}")
        return 1

    # A build dir configured against a different source tree never produces
    # what you expect; stop instead of half-building the wrong installation.
    cache = Path(inst["build"]) / "CMakeCache.txt"
    if cache.is_file():
        text = cache.read_text(errors="replace")
        m = re.search(r"^CMAKE_HOME_DIRECTORY:INTERNAL=(.*)$", text, re.M)
        if m and m.group(1).strip() != inst["source"]:
            job.emit(f"ERROR: {cache} was configured for {m.group(1).strip()},")
            job.emit(f"       not {inst['source']}. Run the wipe step first.")
            return 1

    Path(inst["build"]).mkdir(parents=True, exist_ok=True)
    for sub in ("etc", "logs"):
        (Path(inst["install"]) / sub).mkdir(parents=True, exist_ok=True)
    if not os.access(inst["install"], os.W_OK):
        job.emit(f"ERROR: install prefix not writable: {inst['install']}")
        return 1
    return job.run(cmake_argv(inst))


def do_make(job: Job) -> int:
    inst = job.instance
    jobs = int(job.opts.get("jobs") or inst["jobs"])
    jobs = max(1, min(jobs, 256))
    if not (Path(inst["build"]) / "CMakeCache.txt").is_file():
        job.emit(f"ERROR: {inst['build']} is not configured - run the cmake step first")
        return 1
    if "patch" not in job.steps:
        warn_unpatched(job)
    job.progress = 0
    return job.run(["make", "-C", inst["build"], f"-j{jobs}"])


def do_install(job: Job) -> int:
    inst = job.instance
    if not (Path(inst["build"]) / "CMakeCache.txt").is_file():
        job.emit(f"ERROR: {inst['build']} is not configured - run the cmake step first")
        return 1
    # never 'make -jN install': parallel install races on RPATH rewriting
    rc = job.run(["make", "-C", inst["build"], "install"])
    if rc:
        return rc

    prefix = Path(inst["install"])
    created = 0
    for dist in sorted(prefix.glob("etc/**/*.conf.dist")):
        live = dist.with_suffix("")  # strip .dist
        if not live.exists():
            shutil.copy2(dist, live)
            job.emit(f"created {live.relative_to(prefix)} from .dist")
            created += 1
    job.emit(f"conf files: {created} created, existing ones left untouched")

    bindir = prefix / "bin"
    if bindir.is_dir():
        job.emit("")
        job.emit(f"binaries in {bindir}:")
        for f in sorted(bindir.iterdir()):
            if f.is_file() and os.access(f, os.X_OK):
                job.emit(f"    {f.name:<20} {iso(f.stat().st_mtime)}")
    return 0


def do_realmconf(job: Job) -> int:
    """Write this install's realm settings into its installed .conf files."""
    ctx = realm_context()
    masks = ctx["masks"]
    if ctx["conflicts"]:
        job.emit("ERROR: the realm layout has unresolved problems:")
        for c in ctx["conflicts"]:
            job.emit(f"    - {c}")
        job.emit("Fix them under Config > Realms, then run this step again.")
        return 1

    iid = job.instance_id
    wanted = ctx["desired"].get(iid)
    if not wanted:
        job.emit(f"ERROR: {iid} has no realm layout")
        return 1

    entry = next(e for e in ctx["entries"] if e["id"] == iid)
    r = entry["realm"]
    is_owner = iid == ctx["auth"]["owner"]
    job.emit(f"realm {r['id']}  '{r['name']}'  port {r['port']}")
    job.emit(f"world db      {r['world_db']}")
    job.emit(f"characters db {r['characters_db']}")
    job.emit(f"auth db       {ctx['auth']['auth_db']} (shared)")
    creds = ctx["creds"].get(iid, {})
    for pool in realms.POOLS:
        user = (creds.get(pool) or ("", ""))[0]
        job.emit(f"{realms.POOL_CONF_KEY[pool]:<22} account {user!r}")
    for pool in entry.get("extra_pools", []):
        user = (creds.get(pool["key"]) or ("", ""))[0]
        job.emit(f"{pool['conf_key']:<22} account {user!r} -> {pool['db']} "
                 f"(in {pool['file']})")
    # deliberately not called "masks": that name holds the redaction list in
    # this function, and shadowing it silently disables password masking
    bitmask = entry["masks"]
    job.emit(f"updater mask   worldserver {bitmask['world']}, authserver "
             f"{bitmask['login']}, dbimport {bitmask['all']}  "
             f"(pools: {', '.join(k for k in bitmask['bits'] if bitmask['bits'][k])})")
    job.emit(f"data dir      {r['data_dir']}")
    job.emit(f"authserver    {'owned by this install' if is_owner else 'owned by ' + (ctx['auth']['owner'] or '?')}")

    etc = Path(job.instance["install"]) / "etc"
    if not etc.is_dir():
        job.emit(f"ERROR: {etc} does not exist - run the install step first")
        return 1

    touched = 0
    for name, desired in wanted.items():
        path = etc / name
        job.emit("")
        job.emit(f"--- {path}")
        if not path.is_file():
            job.emit("ERROR: not installed yet. Run the install step, which copies")
            job.emit("       the shipped .conf.dist to .conf, then try again.")
            return 1
        try:
            changes, backup = realms.apply_conf(
                path, desired, CONF_BACKUPS / job.instance_id)
        except OSError as exc:
            job.emit(f"ERROR: {exc}")
            return 1
        for c in changes:
            if c["action"] == "same":
                job.emit(f"    ok       {c['key']} = {redact(c['new'], masks)}")
            else:
                old = redact(c["old"], masks) if c["old"] is not None else "(not set)"
                job.emit(f"    {c['action']:<8} {c['key']}: {old} -> {redact(c['new'], masks)}")
                touched += 1
        if backup:
            job.emit(f"    backup of the previous file: {backup}")

    if not touched:
        job.emit("")
        job.emit("Nothing to change - the installed configs already match the layout.")
    else:
        job.emit("")
        job.emit(f"{touched} setting(s) written.")
        job.emit("Restart this worldserver for the changes to take effect "
                 "(DataDir and RealmID are start-up only).")
    return 0


def do_dbcreate(job: Job) -> int:
    """Create this installation's databases and the accounts that use them."""
    ctx = realm_context()
    auth, sec, masks = ctx["auth"], ctx["sec"], ctx["masks"]
    if ctx["conflicts"]:
        job.emit("ERROR: fix these first:")
        for c in ctx["conflicts"]:
            job.emit(f"    - {c}")
        return 1

    iid = job.instance_id
    entry = next((e for e in ctx["entries"] if e["id"] == iid), None)
    if not entry:
        job.emit(f"ERROR: {iid} has no realm layout")
        return 1

    creds = {iid: ctx["creds"][iid]}
    sql = realms.create_sql(auth, [entry], creds,
                            drop_first=bool(job.opts.get("drop_user")),
                            portal=ctx["portal"])

    inst = job.instance
    databases = realms.instance_databases(auth, entry, inst)
    job.emit(f"realm {entry['realm']['id']}  '{entry['realm']['name']}'")
    job.emit(f"databases: {', '.join(databases)}")
    job.emit(f"           {auth['auth_db']} is shared with every other realm")
    for pool in realms.POOLS:
        user = ctx["creds"][iid][pool][0]
        job.emit(f"{realms.POOL_CONF_KEY[pool]:<22} account {user!r}")
    for pool in entry.get("extra_pools", []):
        user = ctx["creds"][iid].get(pool["key"], ("", ""))[0]
        job.emit(f"{pool['conf_key']:<22} account {user!r} -> {pool['db']}")
    if ctx["portal"]:
        job.emit(f"{'player portal':<22} account {ctx['portal'][0]!r} "
                 f"-> {ctx['portal'][2]} (shared with every realm)")
    job.emit("")
    for line in redact(sql, masks).splitlines():
        job.emit(f"    | {line}")

    admin = mysql_creds(auth, sec, admin=True)
    if not admin or not sec.get("admin_password"):
        job.emit("")
        job.emit("ERROR: creating databases, users and grants needs an admin account.")
        job.emit("       Set one under Config > Database, or run the SQL above")
        job.emit("       yourself as root - it is complete and safe to re-run.")
        return 1
    if not mysql_available():
        job.emit("ERROR: the mysql client is not installed.")
        return 1

    job.banner("STEP: run it")
    job.emit(f"$ mysql {admin['user']}@{admin['host']}:{admin['port']}")
    rc, out, err = mysql_exec(sql, admin)
    for line in (out or "").splitlines():
        job.emit(f"    {line}")
    if rc:
        for line in redact(err or "", masks).splitlines():
            job.emit(f"    {line}")
        job.emit("")
        job.emit("ERROR: the SQL did not run cleanly.")
        for line in explain_mysql_error(err, admin["user"]):
            job.emit(f"       {line}")
        return 1
    job.emit("done")

    # Proving each account can actually reach its own database is the point of
    # the exercise - a grant that silently did not apply looks identical here.
    job.banner("STEP: check each account")
    ok = True
    checks = [("login", auth["auth_db"]),
              ("world", entry["realm"]["world_db"]),
              ("characters", entry["realm"]["characters_db"])]
    checks += [(p["key"], p["db"]) for p in entry.get("extra_pools", [])]
    # a module pool has no entry in POOL_CONF_KEY; label it by its own option
    labels = dict(realms.POOL_CONF_KEY)
    labels.update({p["key"]: p["conf_key"] for p in entry.get("extra_pools", [])})
    check_creds = dict(ctx["creds"][iid])
    if ctx["portal"]:
        checks.append(("portal", ctx["portal"][2]))
        check_creds["portal"] = (ctx["portal"][0], ctx["portal"][1])
        labels["portal"] = f"portal ({ctx['portal'][2]})"
    for pool, database in checks:
        user, password = check_creds[pool]
        rc, out, err = mysql_exec(
            "SELECT DATABASE();",
            {"host": auth["host"], "port": auth["port"],
             "user": user, "password": password}, database)
        if rc:
            job.emit(f"    FAILED   {labels.get(pool, pool):<22} {user}@ {database}")
            for line in redact(err or "", masks).splitlines():
                job.emit(f"             {line}")
            for line in explain_mysql_error(err, user):
                job.emit(f"             {line}")
            ok = False
        else:
            job.emit(f"    ok       {labels.get(pool, pool):<22} {user} can use {database}")
    if not ok:
        job.emit("")
        job.emit("ERROR: at least one account cannot reach its database.")
        return 1

    rc, out, _ = mysql_exec("SHOW DATABASES;", admin)
    present = set((out or "").splitlines())
    job.emit("")
    for database in databases:
        job.emit(f"    {database:<32} {'exists' if database in present else 'MISSING'}")
    job.emit("")
    job.emit("The databases are empty. AzerothCore fills them on first start via "
             "Updates.AutoSetup, or run dbimport.")
    return 0


def wipe_targets(ctx: dict, entry: dict, inst: dict, include_auth: bool) -> list[dict]:
    """The databases a wipe would drop, and why each one is in the list.

    The realm's own databases only. The auth database is shared by every realm -
    it holds the accounts - so it is never included unless asked for
    separately, and then it is marked as affecting all of them.
    """
    realm = entry["realm"]
    out = [
        {"db": realm["world_db"], "pool": "world", "shared": False},
        {"db": realm["characters_db"], "pool": "characters", "shared": False},
    ]
    for pool in entry.get("extra_pools", []):
        out.append({"db": pool["db"], "pool": pool["key"], "shared": False})
    if include_auth:
        out.append({"db": ctx["auth"]["auth_db"], "pool": "login", "shared": True})
    return out


def database_sizes(creds: dict, names: list[str]) -> dict:
    """{name: {tables, bytes}} straight from information_schema."""
    if not names:
        return {}
    listed = ", ".join(realms.sql_quote(n) for n in names)
    rc, out, _ = mysql_exec(
        "SELECT table_schema, COUNT(*), COALESCE(SUM(data_length + index_length), 0) "
        f"FROM information_schema.tables WHERE table_schema IN ({listed}) "
        "GROUP BY table_schema;", creds)
    sizes = {n: {"exists": False, "tables": 0, "bytes": 0} for n in names}
    if rc:
        return sizes
    for line in (out or "").splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] in sizes:
            sizes[parts[0]] = {"exists": True, "tables": int(parts[1]),
                               "bytes": int(parts[2] or 0)}
    rc, out, _ = mysql_exec("SHOW DATABASES;", creds)
    present = set((out or "").splitlines())
    for name in names:
        sizes[name]["exists"] = name in present
    return sizes


def do_dbwipe(job: Job) -> int:
    """Drop and recreate this realm's databases so the next start rebuilds them."""
    ctx = realm_context()
    auth, sec, masks = ctx["auth"], ctx["sec"], ctx["masks"]
    iid = job.instance_id
    entry = next((e for e in ctx["entries"] if e["id"] == iid), None)
    if not entry:
        job.emit(f"ERROR: {iid} has no realm layout")
        return 1

    include_auth = bool(job.opts.get("include_auth"))
    confirm = (job.opts.get("confirm") or "").strip()
    if confirm != iid:
        job.emit(f"ERROR: this drops databases and cannot be undone, so it needs the")
        job.emit(f"       installation's own name as confirmation. Expected {iid!r}.")
        return 1

    targets = wipe_targets(ctx, entry, job.instance, include_auth)

    # Dropping a database from under a running server corrupts its session
    # state and it will not rebuild the schema until restarted anyway.
    for sp in service_specs():
        if sp["instance"] != iid and not (include_auth and sp["kind"] == "auth"):
            continue
        st = services.status(sp, SERVICE_HANDLES.get(sp["key"]), read_conf=realms.read_conf)
        if st["state"] in ("running", "stopping"):
            job.emit(f"ERROR: {sp['name']} for {sp['instance']} is {st['state']} "
                     f"(pid {st['pid']}).")
            job.emit("       Stop it before wiping - the schema is only rebuilt at")
            job.emit("       start-up, and dropping it underneath a live server does not")
            job.emit("       give you a clean slate.")
            return 1

    admin = mysql_creds(auth, sec, admin=True)
    if not admin or not sec.get("admin_password"):
        job.emit("ERROR: dropping and recreating databases needs the admin account.")
        job.emit("       Set one under Config > Database.")
        return 1
    if not mysql_available():
        job.emit("ERROR: the mysql client is not installed.")
        return 1

    sizes = database_sizes(admin, [t["db"] for t in targets])
    job.emit(f"realm {entry['realm']['id']}  '{entry['realm']['name']}'")
    job.emit("")
    for t in targets:
        info = sizes.get(t["db"], {})
        state = ("does not exist" if not info.get("exists")
                 else f"{info['tables']} tables, {human(info['bytes'])}")
        note = "  <- SHARED BY EVERY REALM" if t["shared"] else ""
        job.emit(f"    {t['db']:<34} {state}{note}")
    if not include_auth:
        job.emit("")
        job.emit(f"    {auth['auth_db']} is left alone - it holds the accounts and is")
        job.emit("    shared by every realm.")

    if job.opts.get("backup"):
        job.banner("STEP: dump first")
        DB_DUMPS.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for t in targets:
            if not sizes.get(t["db"], {}).get("exists"):
                continue
            dest = DB_DUMPS / f"{t['db']}.{stamp}.sql"
            job.emit(f"dumping {t['db']} -> {dest}")
            rc, err = mysql_dump(t["db"], admin, dest)
            if rc:
                job.emit(f"ERROR: dump failed: {redact(err, masks)}")
                job.emit("       nothing has been dropped.")
                return 1
            job.emit(f"    {human(dest.stat().st_size)}")

    job.banner("STEP: drop and recreate")
    statements = []
    for t in targets:
        statements.append(f"DROP DATABASE IF EXISTS `{t['db']}`;")
        statements.append(f"CREATE DATABASE `{t['db']}` {realms.CHARSET_CLAUSE};")
    sql = "\n".join(statements)
    for line in sql.splitlines():
        job.emit(f"    | {line}")
    rc, out, err = mysql_exec(sql, admin)
    if rc:
        job.emit(redact(err or "", masks))
        job.emit("ERROR: the wipe did not complete.")
        return 1

    # the grants were attached to the database name, which still exists, but
    # re-running them costs nothing and covers a hand-edited setup
    job.emit("")
    job.emit("re-applying grants for the recreated databases")
    grant = realms.create_sql(auth, [entry], {iid: ctx["creds"][iid]},
                              portal=ctx["portal"])
    rc, out, err = mysql_exec(grant, admin)
    if rc:
        job.emit(f"WARNING: {redact(err or '', masks)}")

    after = database_sizes(admin, [t["db"] for t in targets])
    job.emit("")
    for t in targets:
        info = after.get(t["db"], {})
        job.emit(f"    {t['db']:<34} "
                 f"{'empty' if info.get('exists') and not info['tables'] else info}")
    job.emit("")
    job.emit("Empty. The next start of this realm's worldserver rebuilds the schema "
             "through Updates.AutoSetup, which takes a few minutes.")
    if include_auth:
        job.emit("")
        job.emit("The auth database was wiped too, so every account is gone and the")
        job.emit(f"realmlist is empty - run 'Register realms' again once {auth['owner']}")
        job.emit("has repopulated it, or no realm will appear in the client.")
    return 0


EXPORT_FORMAT = 1


def portable_conf(inst: dict, managed_by_file: dict) -> dict:
    """Each conf file's settings that differ from the shipped .conf.dist.

    Only the differences travel, which makes the bundle version-agnostic: the
    target applies them to whatever its own .conf.dist offers, so an option that
    no longer exists is simply reported rather than written blindly.

    Anything the realm layout owns per install is left out. That set carries
    paths and database credentials, and neither belongs in a file meant to be
    handed to another machine.
    """
    etc = Path(inst["install"]) / "etc"
    out = {}
    if not etc.is_dir():
        return out
    for dist in sorted(etc.glob("**/*.conf.dist")):
        live = dist.with_suffix("")
        if not live.is_file():
            continue
        rel = str(dist.relative_to(etc))[: -len(".dist")]
        managed = managed_by_file.get(rel, set())
        try:
            live_opts = confparse.parse(live)["options"]
            dist_opts = confparse.parse(dist)["options"]
        except OSError:
            continue
        diff = {}
        for name, opt in live_opts.items():
            if name in managed:
                continue
            shipped = dist_opts.get(name)
            if shipped is not None and shipped["raw"] != opt["raw"]:
                diff[name] = opt["raw"]
        if diff:
            out[rel] = diff
    return out


# --------------------------------------------------------------------------
# Version matching between environments
#
# Two installs drift: a module is pulled on the testbed, prod is rebuilt a week
# later off whatever HEAD happened to be, and a bug that was fixed on one is
# still live on the other. The build steps already accept an exact commit for
# the core (`ref`) and per module (`module_refs`), so matching one environment
# to another is really just a question of reading the commits off one and
# handing them to the other. That is all this does - it records hashes, it does
# not move anything by itself.
# --------------------------------------------------------------------------

VERSION_SET_SUFFIX = ".versions.json"


def version_snapshot(instance_id: str) -> dict:
    """Every commit that makes up one installation, right now."""
    cfg = load_config()
    inst = cfg["instances"].get(instance_id)
    if not inst:
        raise ConfigError(f"unknown installation {instance_id!r}")

    core = git_info(Path(inst["source"]), inst.get("branch", ""))
    repos = [{
        "name": "core",
        "kind": "core",
        "repo": inst.get("repo", "") or core.get("remote", ""),
        "branch": core.get("branch", ""),
        "sha": core.get("sha", ""),
        "short": core.get("short", ""),
        "date": core.get("date", ""),
        "subject": core.get("subject", ""),
        "dirty": core.get("dirty", 0),
        "declared": True,
    }]
    for mod in resolved_modules(inst):
        info = git_info(module_path(inst, mod), mod.get("branch", ""))
        repos.append({
            "name": mod["name"],
            "kind": "module",
            "repo": mod.get("repo", "") or info.get("remote", ""),
            "branch": mod.get("branch") or info.get("branch", ""),
            "sha": info.get("sha", ""),
            "short": info.get("short", ""),
            "date": info.get("date", ""),
            "subject": info.get("subject", ""),
            "dirty": info.get("dirty", 0),
            "declared": mod.get("declared", False),
            "is_repo": info.get("is_repo", False),
        })
    return {
        "acbuild_versions": 1,
        "captured": now_iso(),
        "host": os.uname().nodename,
        "instance": instance_id,
        "label": inst.get("label", instance_id),
        "repos": repos,
    }


def list_version_sets() -> list[dict]:
    """Saved snapshots, newest first."""
    if not VERSION_SETS.is_dir():
        return []
    out = []
    for path in VERSION_SETS.iterdir():
        if not path.is_file() or not path.name.endswith(VERSION_SET_SUFFIX):
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            out.append({"name": path.name[:-len(VERSION_SET_SUFFIX)],
                        "error": str(exc), "modified": int(path.stat().st_mtime)})
            continue
        out.append({
            "name": path.name[:-len(VERSION_SET_SUFFIX)],
            "captured": data.get("captured", ""),
            "instance": data.get("instance", ""),
            "host": data.get("host", ""),
            "count": len(data.get("repos", [])),
            "modified": int(path.stat().st_mtime),
        })
    out.sort(key=lambda v: v["modified"], reverse=True)
    return out


def read_version_set(name: str) -> dict:
    """One saved snapshot, by name. Name only - never a path."""
    safe = Path(name).name
    if not safe:
        return {"error": "no name given"}
    path = VERSION_SETS / (safe + VERSION_SET_SUFFIX)
    if not path.is_file():
        return {"error": f"no saved version set called {safe!r}"}
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return {"error": f"cannot read {safe}: {exc}"}


def save_version_set(name: str, data: dict) -> dict:
    """Write a snapshot under a sanitised name."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", Path(name).name).strip("-.")
    if not safe:
        return {"error": "that name has no usable characters in it"}
    VERSION_SETS.mkdir(parents=True, exist_ok=True)
    path = VERSION_SETS / (safe + VERSION_SET_SUFFIX)
    try:
        path.write_text(json.dumps(data, indent=2) + "\n")
    except OSError as exc:
        return {"error": str(exc)}
    return {"ok": True, "name": safe, "path": str(path)}


def _reachable(path: Path, sha: str) -> bool:
    """Is this commit already in the target's object store?"""
    if not sha:
        return False
    rc, _, _ = capture(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=path)
    return rc == 0


def version_compare(source: dict, target_instance: str) -> dict:
    """What the target would have to move to, to match the source.

    Returns a row per repository and a ready-made plan: the `ref` and
    `module_refs` a pull job needs to land the target on exactly these commits.
    """
    cfg = load_config()
    inst = cfg["instances"].get(target_instance)
    if not inst:
        return {"error": f"unknown installation {target_instance!r}"}
    if source.get("error"):
        return source
    if source.get("instance") == target_instance:
        return {"error": "source and target are the same installation"}

    target = version_snapshot(target_instance)
    by_name = {r["name"]: r for r in target["repos"]}
    declared = {m["name"]: m for m in resolved_modules(inst)}

    rows, plan_modules, blockers, warnings = [], {}, [], []
    core_ref = ""

    for want in source["repos"]:
        name = want["name"]
        have = by_name.get(name)
        row = {
            "name": name,
            "kind": want["kind"],
            "want_sha": want.get("sha", ""),
            "want_short": want.get("short", ""),
            "want_date": want.get("date", ""),
            "want_subject": want.get("subject", ""),
            "have_sha": (have or {}).get("sha", ""),
            "have_short": (have or {}).get("short", ""),
            "have_date": (have or {}).get("date", ""),
            "repo": want.get("repo", ""),
            "dirty": (have or {}).get("dirty", 0),
        }
        if not want.get("sha"):
            row["state"] = "unknown"
            if want.get("is_repo") is False:
                warnings.append(f"{name}: the source copy is not a git checkout "
                                "(copied in by hand), so there is no commit to "
                                "match - the target keeps whatever it has")
            else:
                warnings.append(f"{name}: the source has no commit recorded, so "
                                "it cannot be matched")
        elif have is None:
            row["state"] = "missing"
            path = Path(inst["source"]) / "modules" / name
            row["clonable"] = bool(want.get("repo"))
            if want.get("repo"):
                warnings.append(f"{name} is not on {target_instance} - the pull "
                                "will clone it, since a repo url is recorded")
                plan_modules[name] = want["sha"]
            else:
                blockers.append(f"{name} is not on {target_instance} and no repo "
                                "url is recorded, so it cannot be fetched")
        elif have.get("sha") == want.get("sha"):
            row["state"] = "match"
        else:
            row["state"] = "differs"
            path = (Path(inst["source"]) if want["kind"] == "core"
                    else Path(inst["source"]) / "modules" / name)
            row["reachable"] = _reachable(path, want["sha"])
            if want["kind"] == "core":
                core_ref = want["sha"]
            else:
                plan_modules[name] = want["sha"]
            if have.get("dirty"):
                warnings.append(f"{name} has {have['dirty']} uncommitted file(s) "
                                "on the target; the checkout will refuse unless "
                                "you discard local changes")
        rows.append(row)

    extra = [r["name"] for r in target["repos"]
             if r["name"] not in {w["name"] for w in source["repos"]}]
    for name in extra:
        rows.append({"name": name, "kind": "module", "state": "extra",
                     "have_short": by_name[name].get("short", ""),
                     "have_sha": by_name[name].get("sha", ""),
                     "want_short": "", "want_sha": "",
                     "repo": by_name[name].get("repo", "")})
    if extra:
        warnings.append("on the target but not in the source, so left alone: "
                        + ", ".join(extra))

    differing = [r for r in rows if r["state"] in ("differs", "missing")]
    return {
        "source": {"instance": source.get("instance", ""),
                   "captured": source.get("captured", ""),
                   "host": source.get("host", ""),
                   "name": source.get("set_name", "")},
        "target": target_instance,
        "rows": rows,
        "differences": len(differing),
        "plan": {"ref": core_ref, "module_refs": plan_modules},
        "blockers": blockers,
        "warnings": sorted(set(warnings)),
        # two different questions, so two answers: is it safe to run, and is
        # there anything to run. "ok: false" purely because the two already
        # agree would read like a failure.
        "ok": not blockers,
        "actionable": bool(differing),
    }


def build_export(instance_id: str) -> dict:
    """Everything about a realm that another acbuild server can reuse."""
    ctx = realm_context()
    cfg = ctx["cfg"]
    inst = cfg["instances"].get(instance_id)
    if not inst:
        raise ConfigError(f"unknown installation {instance_id!r}")
    entry = next(e for e in ctx["entries"] if e["id"] == instance_id)
    realm = dict(entry["realm"])

    managed_by_file = {name: set(keys)
                       for name, keys in ctx["desired"][instance_id].items()}
    # module connections live in module files; those keys are managed too
    for pool in entry.get("extra_pools", []):
        managed_by_file.setdefault(pool["file"], set()).add(pool["conf_key"])

    core = git_info(Path(inst["source"]), inst.get("branch", ""))
    data = clientdata.status(realm.get("data_dir", ""))

    modules = []
    for mod in resolved_modules(inst):
        info = git_info(module_path(inst, mod), mod.get("branch", ""))
        modules.append({
            "name": mod["name"],
            "repo": mod.get("repo") or info.get("remote", ""),
            "branch": mod.get("branch") or (info.get("branch") or ""),
            "commit": info.get("short", ""),
            "declared": mod.get("declared", False),
        })

    return {
        "acbuild_export": EXPORT_FORMAT,
        "exported_at": now_iso(),
        "exported_from": {
            "host": os.uname().nodename,
            "instance": instance_id,
            "core_repo": inst.get("repo", ""),
            "core_branch": core.get("branch", ""),
            "core_commit": core.get("short", ""),
        },
        "contains_no_credentials": True,
        "instance": {
            "label": inst.get("label", instance_id),
            "flavor": inst.get("flavor", ""),
            "repo": inst.get("repo", ""),
            "branch": inst.get("branch", ""),
            "jobs": inst.get("jobs"),
            "stop_grace": inst.get("stop_grace"),
            "discover_modules": inst.get("discover_modules", True),
            "cmake_extra": inst.get("cmake_extra", []),
            "modules": modules,
        },
        # preferred values; the importer reassigns whatever collides
        "realm": {
            "id": realm.get("id"),
            "name": realm.get("name"),
            "port": realm.get("port"),
            "soap_port": realm.get("soap_port"),
            "ra_port": realm.get("ra_port"),
            "gamebuild": realm.get("gamebuild"),
            "subnet_mask": realm.get("subnet_mask"),
        },
        "client_data": {"tag": (data.get("installed") or {}).get("tag")},
        "conf": portable_conf(inst, managed_by_file),
    }


def plan_import(bundle: dict, target_id: str = "", source: str = "") -> dict:
    """What importing this bundle onto *this* server would do.

    Paths and realm identity are the two things that cannot travel: the source
    tree lives somewhere else on every machine, and an id or port that was free
    on the exporting server may already be taken here. Both are resolved here
    rather than assumed.
    """
    if not isinstance(bundle, dict) or not bundle.get("acbuild_export"):
        return {"error": "that is not an acbuild realm export"}
    if int(bundle["acbuild_export"]) > EXPORT_FORMAT:
        return {"error": f"the bundle is format {bundle['acbuild_export']}, and this "
                         f"acbuild understands up to {EXPORT_FORMAT}"}

    ctx = realm_context()
    cfg = ctx["cfg"]
    existing = ctx["entries"]

    wanted_id = (target_id or bundle["exported_from"].get("instance") or "").strip()
    plan = {"bundle_from": bundle.get("exported_from", {}),
            "exported_at": bundle.get("exported_at"),
            "warnings": [], "id": wanted_id}

    if not ID_RE.match(wanted_id or ""):
        plan["warnings"].append("the installation id may only contain letters, digits, "
                                "'.', '-' and '_'")
    if wanted_id in cfg["instances"]:
        plan["warnings"].append(f"an installation called {wanted_id!r} already exists "
                                "here - choose another id")

    src = (source or "").strip()
    plan["source"] = src
    if not src:
        plan["warnings"].append("choose where the source tree should live on this server")
    else:
        probe = probe_target(src)
        plan["target_path"] = probe
        if probe.get("error"):
            plan["warnings"].append(probe["error"])
        else:
            plan["build"] = probe["build"]
            plan["install"] = probe["install"]

    # realm identity: keep the exported values when free, otherwise move up
    taken_ids = {e["realm"]["id"] for e in existing}
    taken_ports = {e["realm"]["port"] for e in existing}
    taken_soap = {e["realm"]["soap_port"] for e in existing}
    taken_ra = {e["realm"]["ra_port"] for e in existing}
    taken_names = {e["realm"]["name"] for e in existing}

    def free(preferred, taken, start):
        try:
            preferred = int(preferred)
        except (TypeError, ValueError):
            preferred = start
        if preferred not in taken:
            return preferred, False
        candidate = max(list(taken) + [start - 1]) + 1
        while candidate in taken:
            candidate += 1
        return candidate, True

    want = bundle.get("realm", {})
    rid, rid_moved = free(want.get("id"), taken_ids, 1)
    port, port_moved = free(want.get("port"), taken_ports, 8085)
    soap, soap_moved = free(want.get("soap_port"), taken_soap, 7878)
    ra, ra_moved = free(want.get("ra_port"), taken_ra, 3443)

    # realmlist.name is unique and 32 characters, so a clash is resolved by
    # numbering rather than by pasting the id on and truncating mid-word
    def unique_name(preferred, taken, limit=32):
        base = str(preferred or "realm").strip()[:limit]
        if base not in taken:
            return base, False
        for n in range(2, 100):
            suffix = f" {n}"
            candidate = base[: limit - len(suffix)].rstrip() + suffix
            if candidate not in taken:
                return candidate, True
        return base, True

    name, name_moved = unique_name(want.get("name") or wanted_id, taken_names)

    plan["realm"] = {"id": rid, "name": name, "port": port, "soap_port": soap,
                     "ra_port": ra, "gamebuild": want.get("gamebuild", realms.GAMEBUILD),
                     "subnet_mask": want.get("subnet_mask", "255.255.255.0")}

    # Something already in use here is not a problem to report back - it is
    # something resolved. Only what the importer cannot decide alone blocks.
    adjustments = []
    for label, moved, was, now in (
            ("realm id", rid_moved, want.get("id"), rid),
            ("world port", port_moved, want.get("port"), port),
            ("SOAP port", soap_moved, want.get("soap_port"), soap),
            ("RA port", ra_moved, want.get("ra_port"), ra)):
        if moved:
            adjustments.append(f"{label} {was} was taken here, using {now}")
    if name_moved:
        adjustments.append(f"realm name was taken here, using {name!r}")
    plan["adjustments"] = adjustments
    plan["reassigned"] = {k: v for k, v in
                          {"id": rid_moved, "port": port_moved,
                           "soap_port": soap_moved, "ra_port": ra_moved,
                           "name": name_moved}.items() if v}

    conf = bundle.get("conf", {})
    plan["conf_files"] = {name: len(opts) for name, opts in conf.items()}
    plan["conf_total"] = sum(len(o) for o in conf.values())
    plan["modules"] = bundle.get("instance", {}).get("modules", [])
    plan["client_data"] = bundle.get("client_data", {})
    plan["ok"] = not plan["warnings"]
    return plan


def apply_import(bundle: dict, plan: dict) -> dict:
    """Write the imported instance into the config and stash its settings."""
    inst_src = bundle.get("instance", {})
    entry = {
        "id": plan["id"],
        "label": inst_src.get("label") or plan["id"],
        "source": plan["source"],
        "build": plan["build"],
        "install": plan["install"],
        "repo": inst_src.get("repo", ""),
        "branch": inst_src.get("branch", ""),
        "modules": [{"name": m["name"], "repo": m.get("repo", ""),
                     "branch": m.get("branch", "")}
                    for m in inst_src.get("modules", [])
                    if m.get("declared") and m.get("repo")],
        "realm": {**plan["realm"],
                  "data_dir": str(Path(plan["install"]) / "data")},
    }
    for key in ("flavor", "jobs", "stop_grace", "cmake_extra"):
        if inst_src.get(key):
            entry[key] = inst_src[key]
    if inst_src.get("discover_modules") is False:
        entry["discover_modules"] = False

    raw = load_raw_config()
    raw.setdefault("instances", []).append(entry)
    errors = save_config_text(json.dumps(raw, indent=2))
    if errors:
        return {"ok": False, "errors": errors}

    IMPORTS.mkdir(parents=True, exist_ok=True)
    stash = IMPORTS / f"{plan['id']}.json"
    stash.write_text(json.dumps(bundle, indent=1) + "\n")
    return {"ok": True, "instance": entry, "settings_stashed": str(stash),
            "conf_total": plan["conf_total"]}


def do_confimport(job: Job) -> int:
    """Apply the conf settings that came with an imported realm."""
    stash = IMPORTS / f"{job.instance_id}.json"
    if not stash.is_file():
        job.emit(f"ERROR: no imported settings for {job.instance_id} "
                 f"(looked for {stash})")
        return 1
    try:
        bundle = json.loads(stash.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        job.emit(f"ERROR: {exc}")
        return 1

    src = bundle.get("exported_from", {})
    job.emit(f"settings exported from {src.get('host','?')} "
             f"({src.get('instance','?')}) at {bundle.get('exported_at','?')}")
    job.emit(f"core there: {src.get('core_branch','?')} {src.get('core_commit','')}")
    job.emit("")

    etc = Path(job.instance["install"]) / "etc"
    if not etc.is_dir():
        job.emit(f"ERROR: {etc} does not exist yet - build and install this "
                 "installation first, then run this step.")
        return 1

    applied = unknown = same = 0
    for rel, options in (bundle.get("conf") or {}).items():
        live = etc / rel
        job.emit(f"--- {rel}")
        if not live.is_file():
            job.emit(f"    not installed here - skipping {len(options)} setting(s)")
            job.emit("    (its module is probably not built into this install)")
            unknown += len(options)
            continue
        present = confparse.parse(live)["options"]
        wanted, missing = {}, []
        for name, value in options.items():
            if name not in present:
                missing.append(name)
            elif present[name]["raw"] != value:
                wanted[name] = value
            else:
                same += 1
        if missing:
            job.emit(f"    {len(missing)} setting(s) do not exist in this version: "
                     + ", ".join(sorted(missing)[:6])
                     + ("..." if len(missing) > 6 else ""))
            unknown += len(missing)
        if not wanted:
            job.emit(f"    nothing to change")
            continue
        backup_dir = CONF_BACKUPS / job.instance_id
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{live.name}.{time.strftime('%Y%m%d-%H%M%S')}.preimport.bak"
        shutil.copy2(live, backup)
        try:
            changes = confparse.set_values(live, wanted)
        except OSError as exc:
            job.emit(f"    ERROR: {exc}")
            return 1
        for c in changes:
            job.emit(f"    {c['name']}: {c['old']} -> {c['new']}")
        applied += len(changes)

    job.emit("")
    job.emit(f"{applied} setting(s) applied, {same} already matched, "
             f"{unknown} not applicable here")
    job.emit("Realm identity, paths and database connections were never part of the "
             "export - apply realm config for those.")
    return 0


# WotLK race/class ids, for readable listings only
RACES = {1: "Human", 2: "Orc", 3: "Dwarf", 4: "Night Elf", 5: "Undead", 6: "Tauren",
         7: "Gnome", 8: "Troll", 10: "Blood Elf", 11: "Draenei"}
CLASSES = {1: "Warrior", 2: "Paladin", 3: "Hunter", 4: "Rogue", 5: "Priest",
           6: "Death Knight", 7: "Shaman", 8: "Mage", 9: "Warlock", 11: "Druid"}


def list_characters(instance_id: str) -> dict:
    """The characters on one realm.

    The only read the panel makes of a characters database. Every change to
    game state still goes through the server's own commands - this exists so a
    character can be picked from a list instead of typed from memory.
    """
    ctx = realm_context()
    cfg, auth, sec = ctx["cfg"], ctx["auth"], ctx["sec"]
    inst = cfg["instances"].get(instance_id)
    if not inst:
        return {"error": "unknown installation"}
    entry = next(e for e in ctx["entries"] if e["id"] == instance_id)
    creds = ctx["creds"][instance_id]

    user, password = creds["characters"]
    if not user or not password:
        return {"error": "no characters-database credentials stored for this install"}
    if not mysql_available():
        return {"error": "the mysql client is not installed"}

    db = entry["realm"]["characters_db"]
    rc, out, err = mysql_exec(
        "SELECT guid, account, name, race, class, level, online, "
        "COALESCE(totaltime, 0) FROM characters WHERE deleteDate IS NULL "
        "ORDER BY level DESC, name LIMIT 500;",
        {"host": auth["host"], "port": auth["port"], "user": user, "password": password},
        db)
    if rc:
        return {"error": redact(err, ctx["masks"])}

    rows = []
    accounts = set()
    for line in (out or "").splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 8:
            continue
        rows.append({
            "guid": int(f[0]), "account": int(f[1]), "name": f[2],
            "race": RACES.get(int(f[3]), f[3]), "class": CLASSES.get(int(f[4]), f[4]),
            "level": int(f[5]), "online": f[6] == "1",
            "playtime_hours": round(int(f[7]) / 3600, 1),
        })
        accounts.add(int(f[1]))

    # account names live in the shared auth database, which the characters
    # account cannot read - resolve them with the login account instead
    names = {}
    login_user, login_pw = creds["login"]
    if accounts and login_user and login_pw:
        ids = ",".join(str(a) for a in sorted(accounts))
        rc, out, _ = mysql_exec(
            f"SELECT id, username FROM account WHERE id IN ({ids});",
            {"host": auth["host"], "port": auth["port"],
             "user": login_user, "password": login_pw}, auth["auth_db"])
        if rc == 0:
            for line in (out or "").splitlines()[1:]:
                f = line.split("\t")
                if len(f) == 2:
                    names[int(f[0])] = f[1]
    for row in rows:
        row["account_name"] = names.get(row["account"], "")

    return {"instance": instance_id, "realm": entry["realm"]["id"],
            "database": db, "characters": rows, "count": len(rows)}


# PlayerDump refuses a load when the destination account already holds ten
# characters on that realm - and the ten is hardcoded in the core, not read
# from CharactersPerRealm:
#
#   PlayerDump.cpp:766  uint32 charcount = AccountMgr::GetCharactersCount(account);
#   PlayerDump.cpp:767  if (charcount >= 10) return DUMP_TOO_MANY_CHARS;
#
# so the panel checks against the same number rather than the config value.
PDUMP_CHARACTER_LIMIT = 10


def account_slots(instance_id: str, account_name: str) -> dict:
    """How many characters `account_name` already has on one realm.

    Read-only, like the character listing. Lets the copy fail before it
    writes a dump the target could never load.
    """
    ctx = realm_context()
    auth = ctx["auth"]
    entry = next((e for e in ctx["entries"] if e["id"] == instance_id), None)
    if not entry:
        return {"error": "unknown installation"}
    creds = ctx["creds"][instance_id]
    if not mysql_available():
        return {"error": "the mysql client is not installed"}

    login_user, login_pw = creds["login"]
    if not login_user or not login_pw:
        return {"error": "no login-database credentials stored"}
    safe = account_name.replace("\\", "\\\\").replace("'", "''")
    rc, out, err = mysql_exec(
        f"SELECT id FROM account WHERE username = UPPER('{safe}');",
        {"host": auth["host"], "port": auth["port"],
         "user": login_user, "password": login_pw}, auth["auth_db"])
    if rc:
        return {"error": redact(err, ctx["masks"])}
    ids = (out or "").splitlines()[1:]
    if not ids:
        return {"error": f"there is no account named {account_name!r}"}
    account_id = int(ids[0])

    chr_user, chr_pw = creds["characters"]
    rc, out, err = mysql_exec(
        f"SELECT COUNT(*), COALESCE(MAX(guid), 0) FROM characters "
        f"WHERE account = {account_id} AND deleteDate IS NULL;",
        {"host": auth["host"], "port": auth["port"],
         "user": chr_user, "password": chr_pw}, entry["realm"]["characters_db"])
    if rc:
        return {"error": redact(err, ctx["masks"])}
    fields = (out or "").splitlines()[1].split("\t")
    used, max_guid = int(fields[0]), int(fields[1])
    return {"account": account_name, "account_id": account_id, "used": used,
            "limit": PDUMP_CHARACTER_LIMIT, "max_guid": max_guid,
            "room": used < PDUMP_CHARACTER_LIMIT}


def loaded_character(instance_id: str, account_id: int, after_guid: int) -> dict | None:
    """The row a `pdump load` just created, so we can report its real name.

    The console reply says only "Character loaded successfully!", and the
    name is not necessarily the one that was asked for - see do_charcopy.
    """
    ctx = realm_context()
    auth = ctx["auth"]
    entry = next((e for e in ctx["entries"] if e["id"] == instance_id), None)
    if not entry:
        return None
    chr_user, chr_pw = ctx["creds"][instance_id]["characters"]
    rc, out, _ = mysql_exec(
        f"SELECT guid, name, at_login FROM characters WHERE account = {account_id} "
        f"AND guid > {after_guid} ORDER BY guid DESC LIMIT 1;",
        {"host": auth["host"], "port": auth["port"],
         "user": chr_user, "password": chr_pw}, entry["realm"]["characters_db"])
    rows = (out or "").splitlines()[1:] if rc == 0 else []
    if not rows:
        return None
    guid, name, at_login = rows[0].split("\t")
    return {"guid": int(guid), "name": name, "at_login": int(at_login)}


def do_charcopy(job: Job) -> int:
    """Copy a character to another realm using the servers' own pdump commands.

    A character is spread over roughly a hundred tables and its items live in
    their own guid space, so this drives AzerothCore's PlayerDump rather than
    touching either database: `pdump write` on the source, then `pdump load` on
    the target, which reassigns the guids and validates as it goes.
    """
    ctx = realm_context()
    masks = ctx["masks"]
    source_id = job.instance_id
    target_id = (job.opts.get("target_instance") or "").strip()
    character = (job.opts.get("character") or "").strip()
    new_name = (job.opts.get("new_name") or "").strip()
    account = (job.opts.get("account") or "").strip()

    if not character or not target_id:
        job.emit("ERROR: a character and a target installation are both required")
        return 1
    if target_id == source_id:
        job.emit("ERROR: source and target are the same realm. Use the server's own "
                 "'pdump copy' for a duplicate within one realm.")
        return 1
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", character):
        job.emit("ERROR: that character name is not one the console can take")
        return 1
    if new_name and not re.fullmatch(r"[A-Za-z]{2,12}", new_name):
        job.emit("ERROR: a new name must be 2-12 letters")
        return 1
    if account and not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", account):
        job.emit("ERROR: that account name is not one the console can take")
        return 1

    src_sp, src_st = None, None
    dst_sp, dst_st = None, None
    for sp in world_service_specs():
        st = services.status(sp, SERVICE_HANDLES.get(sp["key"]), read_conf=realms.read_conf)
        if sp["instance"] == source_id:
            src_sp, src_st = sp, st
        elif sp["instance"] == target_id:
            dst_sp, dst_st = sp, st
    if not src_sp or not dst_sp:
        job.emit(f"ERROR: no worldserver known for "
                 f"{source_id if not src_sp else target_id}")
        return 1
    for label, sp, st in (("source", src_sp, src_st), ("target", dst_sp, dst_st)):
        if st["state"] != "running":
            job.emit(f"ERROR: the {label} realm's worldserver ({sp['instance']}) is "
                     f"{st['state']}. Both must be running - the copy is done by the "
                     "servers themselves, through their consoles.")
            return 1

    src_entry = next(e for e in ctx["entries"] if e["id"] == source_id)
    dst_entry = next(e for e in ctx["entries"] if e["id"] == target_id)
    job.emit(f"from  realm {src_entry['realm']['id']} {src_entry['realm']['name']!r} "
             f"({source_id})")
    job.emit(f"to    realm {dst_entry['realm']['id']} {dst_entry['realm']['name']!r} "
             f"({target_id})")
    job.emit(f"char  {character}" + (f" -> {new_name}" if new_name else ""))

    listing = list_characters(source_id)
    row = None
    if not listing.get("error"):
        row = next((c for c in listing["characters"]
                    if c["name"].lower() == character.lower()), None)
    if row:
        job.emit(f"      level {row['level']} {row['race']} {row['class']}, "
                 f"account {row['account_name'] or row['account']}")
        if row["online"]:
            job.emit("")
            job.emit("ERROR: that character is online. A dump is taken from the")
            job.emit("       database, so anything not yet saved would be lost.")
            job.emit("       Log it out (or run 'saveall' on the source console) first.")
            return 1
        account = account or row["account_name"]
    if not account:
        job.emit("ERROR: could not work out which account to load into - give one")
        return 1
    job.emit(f"      loading into account {account!r} "
             "(accounts are shared by every realm)")

    slots = account_slots(target_id, account)
    if slots.get("error"):
        job.emit(f"ERROR: {slots['error']}")
        return 1
    job.emit(f"      that account holds {slots['used']} of {slots['limit']} "
             f"characters on realm {dst_entry['realm']['id']}")
    if not slots["room"]:
        job.emit("")
        job.emit(f"ERROR: the account is full there. PlayerDump refuses a load at "
                 f"{slots['limit']}")
        job.emit("       characters, so the dump would be written and then rejected.")
        job.emit("       Copy into another account, or free a slot on that realm")
        job.emit("       first ('character erase <name>' on its console).")
        return 1

    # The loader only keeps the requested name when it is free; otherwise it
    # clears it and builds one from the dumped name plus the new guid in hex,
    # flagging at_login = 1 so the player must rename on first login
    # (PlayerDump.cpp, DTT_CHARACTER: "generate a temporary name"). Nothing
    # fails, so say up front what to expect.
    if not new_name:
        job.emit("")
        job.emit("NOTE: no new name was given, so the server will name the copy after")
        job.emit("      the original plus its new guid in hex and require a rename at")
        job.emit("      first login. Give a free name to avoid that.")

    if src_entry["realm"]["world_db"] != dst_entry["realm"]["world_db"]:
        job.emit("")
        job.emit("NOTE: the two realms use different world databases. Items, quests or")
        job.emit("      spells the character has that the target's content does not")
        job.emit("      define will not resolve there.")

    dump_name = f"acbuild-{source_id}-{character}-{time.strftime('%Y%m%d%H%M%S')}.dump"
    src_file = Path(src_sp["cwd"]) / dump_name
    dst_file = Path(dst_sp["cwd"]) / dump_name

    job.banner("STEP: dump on the source realm")
    job.emit(f"file: {src_file}")
    ok, out, err = console_send(src_sp, f"pdump write {dump_name} {character}",
                                masks, wait=20.0)
    for line in out:
        job.emit(f"    {line}")
    if not ok:
        job.emit(f"ERROR: {err}")
        return 1
    if not src_file.is_file():
        job.emit("")
        job.emit("ERROR: the server reported no file. Check the console output above -")
        job.emit("       a missing character or a name it could not resolve both look")
        job.emit("       like this.")
        return 1
    job.emit(f"wrote {human(src_file.stat().st_size)}")

    job.banner("STEP: hand the dump to the target realm")
    try:
        shutil.move(str(src_file), str(dst_file))
    except OSError as exc:
        job.emit(f"ERROR: {exc}")
        src_file.unlink(missing_ok=True)
        return 1
    job.emit(f"moved to {dst_file}")
    job.emit("(PlayerDump.DisallowPaths is on, so each server only reads dumps from")
    job.emit(" its own working directory)")

    job.banner("STEP: load on the target realm")
    before_guid = slots["max_guid"]
    command = f"pdump load {dump_name} {account}"
    if new_name:
        command += f" {new_name}"
    ok, out, err = console_send(dst_sp, command, masks, wait=30.0)
    for line in out:
        job.emit(f"    {line}")
    loaded = any("success" in l.lower() for l in out)
    if not ok:
        job.emit(f"ERROR: {err}")

    job.banner("STEP: clean up")
    # a dump that failed to load is kept, so it can be looked at or loaded by
    # hand; one that loaded has served its purpose
    for f in (src_file, dst_file):
        if not f.exists():
            continue
        if not loaded:
            job.emit(f"kept {f} (the load failed - this is the dump it tried)")
            continue
        try:
            f.unlink()
            job.emit(f"removed {f}")
        except OSError as exc:
            job.emit(f"could not remove {f}: {exc}")

    if not loaded:
        job.emit("")
        joined = " ".join(out).lower()
        if "max amount allowed characters" in joined:
            job.emit("ERROR: the account is full on that realm - PlayerDump allows ten")
            job.emit(f"       characters ({slots['used']} were counted before this ran).")
        elif "does not exist" in joined or "no such file" in joined:
            job.emit("ERROR: the target could not open the dump. It is left in place")
            job.emit("       above - check the worldserver may read its own bin/.")
        elif "broken" in joined:
            job.emit("ERROR: the target read the dump as malformed. The two cores may")
            job.emit("       be too far apart in version to exchange dumps.")
        else:
            job.emit("ERROR: the target did not report success. Its reply is above.")
        return 1

    made = loaded_character(target_id, slots["account_id"], before_guid)
    job.emit("")
    if not made:
        job.emit(f"The target reported success but the new row could not be read "
                 f"back. Look for the copy on realm {dst_entry['realm']['id']}.")
        return 0

    job.emit(f"Created {made['name']!r} (guid {made['guid']}) on realm "
             f"{dst_entry['realm']['id']}. The original is untouched.")
    wanted = new_name or character
    if made["name"].lower() != wanted.lower():
        job.emit("")
        job.emit(f"The name {wanted!r} was already taken on that realm, so the server")
        job.emit(f"named the copy {made['name']!r} instead - the original plus its new")
        job.emit("guid in hex. This is PlayerDump's own fallback, not an error.")
    if made["at_login"] & 1:
        job.emit("It is flagged to be renamed at first login.")
    return 0


# The MOTD lives in the *auth* database, in `motd`, keyed by realmid, with
# realmid -1 as the fallback every realm shares. `@` separates the lines the
# client shows. Reading it is a plain SELECT; writing goes through the
# server's own `server set motd` command, which does the REPLACE itself.
MOTD_MAX = 3000


def motd_read(instance_id: str) -> dict:
    """This realm's MOTD, and the shared default behind it."""
    ctx = realm_context()
    auth = ctx["auth"]
    entry = next((e for e in ctx["entries"] if e["id"] == instance_id), None)
    if not entry:
        return {"error": "unknown installation"}
    if not mysql_available():
        return {"error": "the mysql client is not installed"}
    user, password = ctx["creds"][instance_id]["login"]
    if not user or not password:
        return {"error": "no login-database credentials stored for this install"}

    realm_id = int(entry["realm"]["id"])
    creds = {"host": auth["host"], "port": auth["port"],
             "user": user, "password": password}
    rc, out, err = mysql_exec(
        f"SELECT realmid, REPLACE(REPLACE(text, '\\r', ''), '\\n', ' ') FROM motd "
        f"WHERE realmid IN ({realm_id}, -1) ORDER BY realmid DESC;",
        creds, auth["auth_db"])
    if rc:
        return {"error": redact(err, ctx["masks"])}

    rows = {}
    for line in (out or "").splitlines()[1:]:
        parts = line.split("\t", 1)
        if len(parts) == 2:
            rows[int(parts[0])] = parts[1]

    own = rows.get(realm_id)
    shared = rows.get(-1)
    return {
        "instance": instance_id,
        "realm": {"id": realm_id, "name": entry["realm"]["name"]},
        "text": own if own is not None else "",
        "has_own": own is not None,
        # what the realm actually serves right now: its own row wins, else -1
        "effective": own if own is not None else (shared or ""),
        "shared_default": shared,
        "lines": (own if own is not None else (shared or "")).split("@"),
        "separator": "@",
        "max_length": MOTD_MAX,
    }


def motd_console(ctx: dict, instance_id: str) -> tuple:
    """Which running worldserver can carry out the change.

    `server set motd` takes the realm id and writes it to the shared auth
    database, so *any* running worldserver can set *any* realm's MOTD. It is
    worth knowing why that is not free: the handler also calls
    `sMotdMgr->SetMotd()` unconditionally, so a borrowed server would start
    serving the other realm's text until it reloads. The caller repairs that
    with `reload motd`, which re-reads the borrowed server's own row.
    """
    own, borrowed = None, None
    for sp in world_service_specs():
        st = services.status(sp, SERVICE_HANDLES.get(sp["key"]),
                             read_conf=realms.read_conf)
        if st["state"] != "running":
            continue
        if sp["instance"] == instance_id:
            own = sp
            break
        if borrowed is None:
            borrowed = sp
    if own:
        return own, False, ""
    if borrowed:
        return borrowed, True, ""
    return None, False, ("no worldserver is running. The MOTD is set through a "
                         "server's own console, so at least one realm has to be up "
                         "- it does not have to be this one.")


def motd_write(instance_id: str, text: str) -> dict:
    """Set one realm's MOTD through a running server's console."""
    ctx = realm_context()
    entry = next((e for e in ctx["entries"] if e["id"] == instance_id), None)
    if not entry:
        return {"error": "unknown installation"}
    text = (text or "").strip()
    if not text:
        return {"error": "an empty MOTD would be refused by the server - use a "
                         "space if you really want it blank"}
    if "\n" in text or "\r" in text:
        return {"error": "the console takes one line: separate the client's lines "
                         "with @ rather than newlines"}
    if len(text) > MOTD_MAX:
        return {"error": f"that is {len(text)} characters; the panel caps it at "
                         f"{MOTD_MAX}"}

    sp, borrowed, why = motd_console(ctx, instance_id)
    if not sp:
        return {"error": why}

    realm_id = int(entry["realm"]["id"])
    masks = ctx["masks"]
    ok, out, err = console_send(
        sp, f"server set motd {realm_id} enUS {text}", masks, wait=10.0)
    if not ok:
        return {"error": err}

    result = {
        "ok": True,
        "applied_by": sp["instance"],
        "borrowed": borrowed,
        "realm_id": realm_id,
        "output": out,
        "notes": [],
    }
    if borrowed:
        # put the borrowed server's own MOTD back; its row was never touched
        rok, rout, rerr = console_send(sp, "reload motd", masks, wait=10.0)
        result["notes"].append(
            f"{sp['instance']}'s console was used because {instance_id}'s "
            f"worldserver is not running. `server set motd` also replaces the "
            f"running server's own MOTD, so `reload motd` was run there to put "
            f"{sp['instance']}'s back"
            + ("" if rok else f" - that failed: {rerr}"))
        result["notes"].append(
            f"{instance_id} will show the new MOTD when it next starts.")
        result["reload"] = rok
    return result


# --------------------------------------------------------------------------
# player portal
#
# acbuild does not run the portal (it is its own systemd unit); it reads the
# portal's tables with the portal's credentials and enqueues console_action
# rows that the portal's worker carries out. The portal package is imported
# here so both sides use one set of queries and one display_state().
# --------------------------------------------------------------------------

PORTAL_UNCONFIGURED = ("portal database is not configured - set auth.portal and "
                       "db_passwords.portal")


def portal_modules():
    from portal import db as pdb, game as pgame, store as pstore  # noqa: PLC0415
    return pdb, pgame, pstore


def portal_configured() -> bool:
    return common.portal_db(load_raw_config(), load_secrets()) is not None


def portal_health() -> dict:
    """Ask the running portal for its /healthz."""
    settings = common.portal_settings(load_raw_config())
    host = settings["host"] if settings["host"] not in ("0.0.0.0", "", "::") else "127.0.0.1"
    url = f"http://{host}:{settings['port']}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            return {"reachable": True, "health": json.loads(resp.read().decode()), "error": ""}
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode())
        except ValueError:
            body = None
        return {"reachable": True, "health": body, "error": f"portal answered {exc.code}"}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"reachable": False, "health": None, "error": str(getattr(exc, "reason", exc))}


def portal_card_status() -> dict:
    """The Portal card under Services: config, reachability, a few counters."""
    settings = common.portal_settings(load_raw_config())
    out = {"configured": portal_configured(), "host": settings["host"],
           "port": settings["port"], "base_url": settings["base_url"],
           "trusted_proxies": settings["trusted_proxies"],
           "reachable": False, "enabled": None, "pending": None, "failed": None,
           "worlds_running": None, "error": ""}
    if not out["configured"]:
        out["error"] = PORTAL_UNCONFIGURED
        return out
    h = portal_health()
    out["reachable"] = h["reachable"]
    out["error"] = h["error"]
    health = h["health"] or {}
    out["enabled"] = health.get("enforcement_enabled")
    out["pending"] = health.get("pending_actions")
    out["failed"] = health.get("failed_actions")
    out["worlds_running"] = health.get("worlds_running")
    out["uptime"] = health.get("uptime_seconds")
    out["donations_configured"] = health.get("donations_configured")
    return out


def _portal_redacted(data) -> dict:
    masks = mask_values(load_secrets(), load_raw_config())
    return json.loads(redact(json.dumps(data), masks))


def portal_overview() -> dict:
    """GET /api/portal - everything the Portal modal shows."""
    if not portal_configured():
        return {"error": PORTAL_UNCONFIGURED, "configured": False}
    pdb, pgame, pstore = portal_modules()
    cfg = load_config()
    raw = load_raw_config()
    prefixes = common.bot_prefixes(cfg, raw)
    try:
        enabled = pstore.enforcement_enabled()
        enabled_at = pdb.setting("enforcement_enabled_at")
        rows = pdb.query(
            f"SELECT g.{pstore.GAME_COLUMNS.replace(', ', ', g.')}, a.email "
            "FROM game_account g LEFT JOIN portal_account a ON a.id = g.portal_account_id "
            "ORDER BY g.username")
        pending = pstore.pending_game_account_ids()
        actions = pstore.recent_actions(50)
        tips = pstore.recent_tips(30)
        tip_totals = pstore.tip_totals()
    except pdb.Error as exc:
        return {"error": str(exc), "configured": True}

    gm_ids: set = set()
    bot_count = existing_count = None
    try:
        gm_ids = pgame.gm_ids()
        names = [name for _, name in pgame.all_accounts()]
        bot_count = sum(1 for name in names if common.is_bot_name(name, prefixes))
        existing_count = len(names) - bot_count
    except pdb.Error:
        pass

    accounts = []
    for r in rows:
        r = pstore._game_row(r)
        gm = r["acore_account_id"] in gm_ids
        desired = pgame.desired_state(r, gm, prefixes)
        actual = r.get("enforcement_state") or "unknown"
        state = pgame.display_state(r, desired, "playable" if actual == "unknown" else actual,
                                    r["id"] in pending)
        r["gm"] = gm
        r["bot"] = common.is_bot_name(r["username"], prefixes)
        r["pending"] = r["id"] in pending
        r["display_state"] = state
        for key in ("enforcement_checked_at", "created_at", "updated_at"):
            r[key] = pdb.iso(r[key]) if r.get(key) else None
        accounts.append(r)
    for a in actions:
        a["has_secret"] = a.get("has_secret") in ("1", 1, True)
        for key in ("created_at", "finished_at"):
            a[key] = pdb.iso(a[key]) if a.get(key) else None
    for t in tips:
        for key in ("created_at", "captured_at"):
            t[key] = pdb.iso(t[key]) if t.get(key) else None
    return _portal_redacted({
        "configured": True,
        "enabled": enabled,
        "enabled_at": pdb.iso(enabled_at) if enabled_at else None,
        "health": portal_health(),
        "bot_prefixes": prefixes,
        "bot_count": bot_count,
        "existing_count": existing_count,
        "marker_reason": pgame.marker_reason(common.portal_settings(raw)["base_url"]),
        "accounts": accounts,
        "actions": actions,
        "tips": tips,
        "tip_totals": tip_totals,
    })


def portal_enable() -> tuple[dict, int]:
    """Register every existing account (bots excluded), then open the portal."""
    pdb, pgame, pstore = portal_modules()
    if pstore.enforcement_enabled():
        return {"error": "the portal is already open"}, 409
    prefixes = common.bot_prefixes(load_config(), load_raw_config())
    existing = pgame.all_accounts()
    keep = [(aid, name) for aid, name in existing if not common.is_bot_name(name, prefixes)]
    bots = len(existing) - len(keep)
    now = pdb.sql_dt(pdb.utcnow())
    for start in range(0, len(keep), 200):
        values = ", ".join(
            f"({pdb.sql_str(name)}, {int(aid)}, 'grandfathered', 1, {now}, {now})"
            for aid, name in keep[start:start + 200])
        pdb.execute("INSERT IGNORE INTO game_account (username, acore_account_id, source, "
                    f"exempt, created_at, updated_at) VALUES {values}")
    pdb.set_setting("enforcement_enabled", "1")
    pdb.set_setting("enforcement_enabled_at", now.strip("'"))
    pstore.request_reconcile()
    return {"ok": True, "grandfathered": len(keep), "bots_skipped": bots}, 200


def portal_game_row(pstore, body: dict):
    try:
        row = pstore.game_account(int(body.get("id")))
    except (TypeError, ValueError):
        row = None
    return row


def portal_exempt(body: dict) -> tuple[dict, int]:
    pdb, pgame, pstore = portal_modules()
    row = portal_game_row(pstore, body)
    if not row:
        return {"error": "unknown game account"}, 404
    pstore.update_game_account(row["id"], exempt=str(1 if body.get("exempt") else 0))
    pstore.enqueue("reconcile", "admin", game_account_id=row["id"])
    pstore.request_reconcile()
    return {"ok": True}, 200


def portal_force(body: dict) -> tuple[dict, int]:
    pdb, pgame, pstore = portal_modules()
    row = portal_game_row(pstore, body)
    if not row:
        return {"error": "unknown game account"}, 404
    mode = body.get("mode") or "none"
    if mode not in ("none", "force_active", "force_inactive"):
        return {"error": "mode must be none, force_active or force_inactive"}, 400
    pstore.update_game_account(row["id"], admin_override=pdb.sql_str(mode))
    pstore.enqueue("reconcile", "admin", game_account_id=row["id"])
    pstore.request_reconcile()
    return {"ok": True}, 200


def portal_link(body: dict) -> tuple[dict, int]:
    pdb, pgame, pstore = portal_modules()
    row = portal_game_row(pstore, body)
    if not row:
        return {"error": "unknown game account"}, 404
    prefixes = common.bot_prefixes(load_config(), load_raw_config())
    email = (body.get("email") or "").strip().lower()
    if not email:
        pstore.update_game_account(row["id"], portal_account_id="NULL")
        return {"ok": True, "linked": None}, 200
    if common.is_bot_name(row["username"], prefixes):
        return {"error": "bot accounts cannot be linked"}, 400
    if row.get("acore_account_id") and pgame.is_gm(row["acore_account_id"]):
        return {"error": "GM accounts cannot be linked"}, 400
    account = pstore.portal_account_by_email(email)
    if not account:
        return {"error": f"no portal account with the address {email}"}, 404
    pstore.update_game_account(row["id"], portal_account_id=str(account["id"]))
    return {"ok": True, "linked": account["email"]}, 200


def portal_retry(body: dict) -> tuple[dict, int]:
    pdb, pgame, pstore = portal_modules()
    try:
        action_id = int(body.get("action_id"))
    except (TypeError, ValueError):
        return {"error": "action_id required"}, 400
    rows = pdb.query(f"SELECT id, kind, status, (secret IS NOT NULL) AS has_secret "
                     f"FROM console_action WHERE id = {action_id}")
    if not rows:
        return {"error": "unknown action"}, 404
    act = rows[0]
    if act["status"] != "failed":
        return {"error": f"only failed actions can be retried (this one is {act['status']})"}, 409
    if act["kind"] in ("create", "setpw") and act["has_secret"] != "1":
        return {"error": "the password is gone - the player has to request again"}, 409
    pstore.update_action(action_id, status="'pending'", attempts="0", last_error="NULL",
                         finished_at="NULL")
    return {"ok": True}, 200


def portal_reconcile() -> tuple[dict, int]:
    pdb, pgame, pstore = portal_modules()
    pstore.request_reconcile()
    return {"ok": True}, 200


def portal_reset_email(body: dict) -> tuple[dict, int]:
    pdb, pgame, pstore = portal_modules()
    email = (body.get("email") or "").strip().lower()
    account = pstore.portal_account_by_email(email) if email else None
    if not account:
        return {"error": f"no portal account with the address {email or '?'}"}, 404
    pstore.enqueue("reset_email", "admin", portal_account_id=account["id"])
    return {"ok": True, "queued": True}, 200


PORTAL_ACTIONS = {
    "enable": lambda body: portal_enable(),
    "exempt": portal_exempt,
    "force": portal_force,
    "link": portal_link,
    "retry": portal_retry,
    "reconcile": lambda body: portal_reconcile(),
    "reset-email": portal_reset_email,
}


def portal_action(name: str, body: dict) -> tuple[dict, int]:
    fn = PORTAL_ACTIONS.get(name)
    if not fn:
        return {"error": "not found"}, 404
    if not portal_configured():
        return {"error": PORTAL_UNCONFIGURED}, 409
    pdb, _, _ = portal_modules()
    try:
        return fn(body)
    except pdb.Error as exc:
        return {"error": str(exc)}, 500


def data_components(ctx: dict, entry: dict, inst: dict) -> list[dict]:
    """The databases that make up one realm, in the order they are exported.

    The same list a wipe would drop, which is the point: those are exactly the
    databases that belong to this realm. The auth database comes last and is
    flagged, because it is shared by every realm on the box.
    """
    labels = {"characters": "the characters that have been played here",
              "world": "the world this realm serves, module content included",
              "login": "accounts and the realm list - SHARED BY EVERY REALM",
              "playerbots": "what the playerbots module has accumulated"}
    out = []
    for target in wipe_targets(ctx, entry, inst, include_auth=True):
        out.append({
            "pool": target["pool"],
            "database": target["db"],
            "shared": target["shared"],
            "about": labels.get(target["pool"], f"the {target['pool']} pool"),
        })
    return out


def drop_all_tables(database: str, creds: dict) -> tuple[int, str]:
    """Empty a database without dropping it, so its grants survive.

    Dropping and recreating the database would take the per-pool grants with
    it - they are attached to the name - so the tables go instead. Foreign keys
    are off for the duration because AzerothCore's schema has them between
    character tables and the drop order is not topological.
    """
    rc, out, err = mysql_exec(
        "SELECT table_name, table_type FROM information_schema.tables "
        f"WHERE table_schema = {realms.sql_quote(database)};", creds)
    if rc:
        return rc, err
    tables, views = [], []
    for line in (out or "").splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        (views if parts[1] == "VIEW" else tables).append(parts[0])
    if not tables and not views:
        return 0, ""
    statements = ["SET FOREIGN_KEY_CHECKS = 0;"]
    if views:
        statements.append("DROP VIEW IF EXISTS "
                          + ", ".join(f"`{v}`" for v in views) + ";")
    for i in range(0, len(tables), 200):
        chunk = tables[i:i + 200]
        statements.append("DROP TABLE IF EXISTS "
                          + ", ".join(f"`{t}`" for t in chunk) + ";")
    statements.append("SET FOREIGN_KEY_CHECKS = 1;")
    rc, _, err = mysql_exec("\n".join(statements), creds, database)
    return rc, err


def _data_setup(job: Job, need_admin: str) -> tuple | None:
    """The checks both data steps share. Emits its own errors."""
    ctx = realm_context()
    iid = job.instance_id
    entry = next((e for e in ctx["entries"] if e["id"] == iid), None)
    if not entry:
        job.emit(f"ERROR: {iid} has no realm layout")
        return None
    missing = dbdata.tools_present()
    if missing:
        job.emit(f"ERROR: {' and '.join(missing)} not installed - "
                 "install the mysql client package")
        return None
    admin = mysql_creds(ctx["auth"], ctx["sec"], admin=True)
    if not admin or not ctx["sec"].get("admin_password"):
        job.emit(f"ERROR: {need_admin} needs the admin database account.")
        job.emit("       Set one under Config > Database.")
        return None
    return ctx, entry, admin


def do_dataexport(job: Job) -> int:
    """Dump this realm's databases into one portable bundle.

    Separate from the config export next door: that one carries the recipe for
    a realm and is a few kilobytes of JSON, this one carries its contents and
    is as big as the databases are.
    """
    setup = _data_setup(job, "exporting databases")
    if not setup:
        return 1
    ctx, entry, admin = setup
    iid = job.instance_id
    inst = ctx["cfg"]["instances"][iid]
    masks = ctx["masks"]

    wanted = job.opts.get("components") or ["characters", "world"]
    if not isinstance(wanted, list):
        job.emit("ERROR: components must be a list of pool names")
        return 1
    available = data_components(ctx, entry, inst)
    by_pool = {c["pool"]: c for c in available}
    unknown = [w for w in wanted if w not in by_pool]
    if unknown:
        job.emit(f"ERROR: this realm has no {', '.join(unknown)} database. "
                 f"It has: {', '.join(by_pool)}")
        return 1
    chosen = [by_pool[w] for w in wanted]

    sizes = database_sizes(admin, [c["database"] for c in chosen])
    realm = entry["realm"]
    job.emit(f"realm {realm['id']}  '{realm['name']}'  ({iid})")
    job.emit("")
    total = 0
    for comp in chosen:
        info = sizes.get(comp["database"], {})
        if not info.get("exists"):
            job.emit(f"ERROR: {comp['database']} does not exist. Nothing to export "
                     "for that component - start the realm once to build it.")
            return 1
        total += info["bytes"]
        flag = "  <- SHARED BY EVERY REALM" if comp["shared"] else ""
        job.emit(f"    {comp['pool']:<12} {comp['database']:<34} "
                 f"{info['tables']:>4} tables  {human(info['bytes']):>10}{flag}")
    job.emit("")
    job.emit(f"    {human(total)} of data before compression")

    # A dump taken with --single-transaction is consistent even while the
    # server runs, but anything a player does after it starts is not in it.
    for sp in world_service_specs():
        if sp["instance"] != iid:
            continue
        st = services.status(sp, SERVICE_HANDLES.get(sp["key"]), read_conf=realms.read_conf)
        if st["state"] == "running":
            job.emit("")
            job.emit("NOTE: the worldserver is running. The dump is a consistent")
            job.emit("      snapshot (--single-transaction), but play after this point")
            job.emit("      is not in it. Stop it first for an exact copy.")

    core = git_info(Path(inst["source"]), inst.get("branch", ""))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    tmp_dir = Path(tempfile.mkdtemp(prefix="acbuild-bundle-"))
    members, records = [], []
    try:
        for comp in chosen:
            job.banner(f"STEP: dump {comp['pool']} ({comp['database']})")
            dest = tmp_dir / f"{comp['pool']}.sql.gz"
            last = [0.0]

            def progress(seen, _last=last, _comp=comp):
                now = time.time()
                if now - _last[0] < 2.0:
                    return
                _last[0] = now
                job.emit(f"    {human(seen)} read")

            result = dbdata.dump_component(
                comp["database"], admin, dest,
                on_start=lambda proc: setattr(job, "proc", proc),
                cancelled=lambda: job.cancel_requested,
                on_progress=progress, env=child_env())
            job.proc = None
            if result["rc"]:
                job.emit(f"ERROR: {redact(result['error'], masks)}")
                return 1
            if result["error"]:
                job.emit(f"    note: {redact(result['error'], masks)}")
            ratio = (result["gz_bytes"] / result["sql_bytes"] * 100
                     if result["sql_bytes"] else 0)
            job.emit(f"    {human(result['sql_bytes'])} of SQL -> "
                     f"{human(result['gz_bytes'])} gzipped ({ratio:.0f}%)")
            members.append((dest.name, dest))
            info = sizes.get(comp["database"], {})
            records.append({
                "pool": comp["pool"],
                "database": comp["database"],
                "file": dest.name,
                "shared": comp["shared"],
                "tables": info.get("tables", 0),
                "live_bytes": info.get("bytes", 0),
                "sql_bytes": result["sql_bytes"],
                "gz_bytes": result["gz_bytes"],
                "sha256": result["sha256"],            # of the SQL
                "gz_sha256": dbdata.file_sha256(dest),  # of the file in the bundle
            })

        manifest = {
            "acbuild_data": dbdata.BUNDLE_FORMAT,
            "created": now_iso(),
            "source": {
                "host": os.uname().nodename,
                "instance": iid,
                "label": inst.get("label", iid),
                "realm_id": realm.get("id"),
                "realm_name": realm.get("name"),
                "gamebuild": realm.get("gamebuild"),
                "core_repo": inst.get("repo", ""),
                "core_branch": core.get("branch", ""),
                "core_commit": core.get("short", ""),
                "core_date": core.get("date", ""),
            },
            "components": records,
        }
        job.banner("STEP: pack the bundle")
        DATA_EXPORTS.mkdir(parents=True, exist_ok=True)
        bundle = DATA_EXPORTS / f"{iid}-{stamp}{dbdata.BUNDLE_SUFFIX}"
        dbdata.write_bundle(bundle, manifest, members)
    except OSError as exc:
        job.emit(f"ERROR: {exc}")
        return 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    job.emit(f"wrote {bundle}")
    job.emit(f"      {human(bundle.stat().st_size)}, "
             f"{len(records)} database{'' if len(records) == 1 else 's'}")
    job.emit("")
    job.emit("The dumps name no database, so this can be restored into a realm")
    job.emit("whose databases are called something else. Download it from the")
    job.emit("Realms > Data tab, or copy it to the other server's imports/ folder.")
    return 0


def do_dataimport(job: Job) -> int:
    """Restore a bundle's databases into this realm.

    Destructive by design - it is a restore - so it wants the installation's
    own name as confirmation, refuses to run under a live server, and backs the
    current contents up first unless told not to.
    """
    setup = _data_setup(job, "restoring databases")
    if not setup:
        return 1
    ctx, entry, admin = setup
    iid = job.instance_id
    inst = ctx["cfg"]["instances"][iid]
    masks = ctx["masks"]

    name = (job.opts.get("bundle") or "").strip()
    if not name:
        job.emit("ERROR: which bundle? Pass its file name.")
        return 1
    path = resolve_bundle(name)
    if not path:
        job.emit(f"ERROR: no bundle named {name!r} in data-exports/ or imports/")
        return 1

    confirm = (job.opts.get("confirm") or "").strip()
    if confirm != iid:
        job.emit("ERROR: a restore replaces this realm's data and cannot be undone,")
        job.emit(f"       so it needs the installation's own name. Expected {iid!r}.")
        return 1

    manifest = dbdata.read_manifest(path)
    if manifest.get("error"):
        job.emit(f"ERROR: {manifest['error']}")
        return 1
    if manifest.get("acbuild_data") != dbdata.BUNDLE_FORMAT:
        job.emit(f"ERROR: this bundle is format {manifest.get('acbuild_data')!r}, "
                 f"and this acbuild reads {dbdata.BUNDLE_FORMAT}")
        return 1

    src = manifest.get("source", {})
    realm = entry["realm"]
    job.emit(f"bundle  {path.name}  ({human(path.stat().st_size)})")
    job.emit(f"from    {src.get('host', '?')}  {src.get('instance', '?')}  "
             f"realm {src.get('realm_id', '?')} '{src.get('realm_name', '')}'")
    job.emit(f"        core {src.get('core_commit', '?')} on "
             f"{src.get('core_branch', '?')}  ({src.get('created', '') or manifest.get('created', '')})")
    job.emit(f"into    {iid}  realm {realm['id']} '{realm['name']}'")

    core = git_info(Path(inst["source"]), inst.get("branch", ""))
    if src.get("core_commit") and core.get("short") != src.get("core_commit"):
        job.emit("")
        job.emit(f"NOTE: this install is on core {core.get('short')}, the bundle came")
        job.emit(f"      from {src.get('core_commit')}. The restored data carries the")
        job.emit("      source's `updates` table, so on next start the updater applies")
        job.emit("      whatever this install has that the source did not. That is the")
        job.emit("      normal path forward; going backwards is not supported.")

    available = {c["pool"]: c for c in data_components(ctx, entry, inst)}
    in_bundle = {c["pool"]: c for c in manifest.get("components", [])}
    wanted = job.opts.get("components") or [p for p in in_bundle if p != "login"]
    missing = [w for w in wanted if w not in in_bundle]
    if missing:
        job.emit(f"ERROR: the bundle has no {', '.join(missing)} dump. "
                 f"It has: {', '.join(in_bundle)}")
        return 1
    unmapped = [w for w in wanted if w not in available]
    if unmapped:
        job.emit(f"ERROR: this realm has no {', '.join(unmapped)} database to restore "
                 "into. Apply the realm config first, or leave that component out.")
        return 1

    # named so that absent == False == the safe default: replace the
    # realm's tables, and back them up first
    replace = not job.opts.get("keep_extra_tables")
    plan = [(in_bundle[w], available[w]) for w in wanted]
    job.emit("")
    for comp, target in plan:
        arrow = "->" if comp["database"] == target["database"] else "->"
        flag = "  <- SHARED BY EVERY REALM" if target["shared"] else ""
        job.emit(f"    {comp['pool']:<12} {comp['database']:<32} {arrow} "
                 f"{target['database']}{flag}")
        job.emit(f"    {'':<12} {human(comp['gz_bytes'])} gzipped, "
                 f"{comp['tables']} tables from the source")
    if any(t["shared"] for _, t in plan):
        job.emit("")
        job.emit("WARNING: this includes the auth database, which every realm on this")
        job.emit("         box shares. Restoring it replaces all accounts and the")
        job.emit("         realm list, for every realm, not just this one.")

    # A restore under a live server corrupts its in-memory state and half its
    # caches; the schema and the caches are only rebuilt at start-up.
    for sp in service_specs():
        shared_here = any(t["shared"] for _, t in plan)
        if sp["instance"] != iid and not (shared_here and sp["kind"] == "auth"):
            continue
        st = services.status(sp, SERVICE_HANDLES.get(sp["key"]), read_conf=realms.read_conf)
        if st["state"] in ("running", "stopping"):
            job.emit("")
            job.emit(f"ERROR: {sp['name']} for {sp['instance']} is {st['state']} "
                     f"(pid {st['pid']}).")
            job.emit("       Stop it first - a restore underneath a running server")
            job.emit("       leaves it serving caches of data that no longer exists.")
            return 1

    job.banner("STEP: check the bundle before touching anything")
    for comp, _ in plan:
        expect = comp.get("gz_sha256", "")
        if not expect:
            job.emit(f"    {comp['file']}: no checksum recorded (older bundle) - "
                     "the SQL is still checked as it is applied")
            continue
        check = dbdata.verify_component(path, comp["file"], expect)
        if not check["ok"]:
            job.emit(f"ERROR: {check['error']}")
            job.emit("       nothing has been restored.")
            return 1
        job.emit(f"    {comp['file']}: {human(check['bytes'])} checksum ok")

    sizes = database_sizes(admin, [t["database"] for _, t in plan])
    if not job.opts.get("skip_backup"):
        job.banner("STEP: back up what is about to be replaced")
        DB_DUMPS.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for _, target in plan:
            info = sizes.get(target["database"], {})
            if not info.get("exists") or not info.get("tables"):
                job.emit(f"    {target['database']}: empty, nothing to back up")
                continue
            dest = DB_DUMPS / f"{target['database']}.{stamp}.prerestore.sql.gz"
            job.emit(f"    {target['database']} -> {dest.name}")
            result = dbdata.dump_component(
                target["database"], admin, dest,
                on_start=lambda proc: setattr(job, "proc", proc),
                cancelled=lambda: job.cancel_requested, env=child_env())
            job.proc = None
            if result["rc"]:
                job.emit(f"ERROR: the backup failed: {redact(result['error'], masks)}")
                job.emit("       nothing has been restored.")
                return 1
            job.emit(f"    {'':<4}{human(result['gz_bytes'])}")

    for comp, target in plan:
        job.banner(f"STEP: restore {comp['pool']} into {target['database']}")
        info = sizes.get(target["database"], {})
        if not info.get("exists"):
            job.emit(f"ERROR: {target['database']} does not exist. Run 'Create "
                     "databases and users' first.")
            return 1
        if replace and info.get("tables"):
            job.emit(f"    dropping {info['tables']} existing tables")
            rc, err = drop_all_tables(target["database"], admin)
            if rc:
                job.emit(f"ERROR: {redact(err, masks)}")
                return 1
        last = [0.0]

        def progress(seen, _last=last):
            now = time.time()
            if now - _last[0] < 2.0:
                return
            _last[0] = now
            job.emit(f"    {human(seen)} applied")

        try:
            with dbdata.open_component(path, comp["file"]) as stream:
                result = dbdata.restore_component(
                    target["database"], admin, stream,
                    on_start=lambda proc: setattr(job, "proc", proc),
                    cancelled=lambda: job.cancel_requested,
                    on_progress=progress, env=child_env(),
                    expect_sha256=comp.get("sha256", ""))
        except (KeyError, OSError, tarfile.TarError) as exc:
            job.emit(f"ERROR: cannot read {comp['file']} from the bundle: {exc}")
            return 1
        finally:
            job.proc = None
        if result["rc"]:
            job.emit(f"ERROR: {redact(result['error'], masks)}")
            return 1
        if result["error"]:
            job.emit(f"    note: {redact(result['error'], masks)}")
        job.emit(f"    applied {human(result['sql_bytes'])} of SQL")

    after = database_sizes(admin, [t["database"] for _, t in plan])
    job.banner("STEP: what is there now")
    for _, target in plan:
        info = after.get(target["database"], {})
        job.emit(f"    {target['database']:<34} {info.get('tables', 0):>4} tables  "
                 f"{human(info.get('bytes', 0)):>10}")
    job.emit("")
    job.emit("Start the realm when ready - the updater will bring the restored")
    job.emit("databases up to this install's core revision.")
    return 0


def resolve_bundle(name: str) -> Path | None:
    """Find a bundle by file name, in the two folders we keep them in.

    Only by name, and only in those folders: a path from a request must not be
    able to reach the rest of the filesystem.
    """
    candidate = Path(name).name
    if not candidate or not candidate.endswith(dbdata.BUNDLE_SUFFIX):
        return None
    for folder in (DATA_EXPORTS, IMPORTS):
        path = folder / candidate
        if path.is_file():
            return path
    return None


def do_realmdb(job: Job) -> int:
    """Create the databases and register every realm in the shared auth DB."""
    ctx = realm_context()
    auth, sec, entries = ctx["auth"], ctx["sec"], ctx["entries"]
    masks = ctx["masks"]
    if ctx["conflicts"]:
        job.emit("ERROR: the realm layout has unresolved problems:")
        for c in ctx["conflicts"]:
            job.emit(f"    - {c}")
        return 1
    if not mysql_available():
        job.emit("ERROR: the mysql client is not installed, so acbuild cannot apply SQL.")
        return 1

    admin = mysql_creds(auth, sec, admin=True)
    runtime = mysql_creds(auth, sec)
    if not runtime and not admin:
        job.emit("ERROR: no database credentials stored. Set them under Config > Database.")
        return 1

    def run(sql, creds, database="", label=""):
        job.emit(f"$ mysql {creds['user']}@{creds['host']}:{creds['port']}"
                 + (f" {database}" if database else "") + (f"   # {label}" if label else ""))
        for line in redact(sql, masks).splitlines():
            job.emit(f"    | {line}")
        rc, out, err = mysql_exec(sql, creds, database)
        for line in (out or "").splitlines():
            job.emit(f"    {line}")
        if rc:
            for line in redact(err or "", masks).splitlines():
                job.emit(f"    {line}")
        return rc

    creds = admin or runtime

    # The realmlist table only exists once the auth database has been populated
    # by dbimport or by the authserver's first start, so say so plainly.
    job.banner("STEP: register realms")
    check = "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = " \
            f"'{auth['auth_db']}' AND table_name = 'realmlist';"
    rc, out, err = mysql_exec(check, creds)
    if rc:
        job.emit(redact(err, masks))
        return 1
    if (out or "0").strip().splitlines()[-1].strip() in ("0", ""):
        job.emit(f"ERROR: {auth['auth_db']}.realmlist does not exist yet, so the realms")
        job.emit("       cannot be registered.")
        job.emit("")
        job.emit(f"       The auth database is populated by the install that owns it")
        job.emit(f"       ({auth['owner']}): run its dbimport once, or start its")
        job.emit("       authserver, which creates the schema via Updates.AutoSetup.")
        job.emit("       Then run this step again.")
        return 1

    if run(realms.realmlist_sql(auth, entries), creds, auth["auth_db"], "realmlist upsert"):
        job.emit("ERROR: could not write the realm rows.")
        return 1

    job.emit("")
    job.emit("Realms now registered:")
    rc, out, _ = mysql_exec(
        "SELECT id, name, address, localAddress, port, flag, gamebuild "
        "FROM realmlist ORDER BY id;", creds, auth["auth_db"])
    for line in (out or "").splitlines():
        job.emit(f"    {line}")
    job.emit("")
    job.emit("A realm shows in the client list unless its flag is 3. The authserver "
             "re-reads this table every "
             f"{auth['realms_state_update_delay']}s, so no restart is needed.")
    return 0


def instance_data_dir(inst_id: str) -> str | None:
    """A realm's DataDir, with the same defaults the realm plan would use."""
    try:
        cfg = load_config()
    except ConfigError:
        return None
    if inst_id not in cfg["instances"]:
        return None
    raw = load_raw_config()
    index = list(cfg["instances"]).index(inst_id)
    realm = realms.realm_settings(cfg["instances"][inst_id], index,
                                  raw.get("realm_address") or "127.0.0.1")
    return realm.get("data_dir")


def do_clientdata(job: Job) -> int:
    """Download a client-data release and extract it into this realm's DataDir."""
    data_dir = instance_data_dir(job.instance_id)
    if not data_dir:
        job.emit("ERROR: no DataDir configured for this installation")
        return 1
    dest = Path(data_dir)
    if not dest.is_absolute():
        job.emit(f"ERROR: DataDir must be absolute, got {dest}")
        return 1

    try:
        listing = clientdata.fetch_releases(CACHE_DIR / "client-data-releases.json")
    except clientdata.DataError as exc:
        job.emit(f"ERROR: {exc}")
        return 1
    releases = listing["releases"]
    if not releases:
        job.emit("ERROR: no releases with a zip asset were found")
        return 1

    wanted = (job.opts.get("tag") or "").strip()
    if wanted:
        release = next((r for r in releases if r["tag"] == wanted), None)
        if not release:
            job.emit(f"ERROR: no release tagged {wanted!r}. Available: "
                     + ", ".join(r["tag"] for r in releases[:10]))
            return 1
    else:
        release = releases[0]
        job.emit(f"no version given - using the latest, {release['tag']}")

    asset = release["asset"]
    job.emit(f"release   {release['tag']}  ({release['name']})")
    job.emit(f"published {release['published']}")
    job.emit(f"asset     {asset['name']}  {human(asset['size'])}")
    job.emit(f"target    {dest}")

    current = clientdata.status(dest)
    if current["installed"]:
        job.emit(f"installed {current['installed'].get('tag')} "
                 f"(extracted {current['installed'].get('extracted_at')})")
        if current["installed"].get("tag") == release["tag"] and not job.opts.get("force"):
            job.emit("")
            job.emit(f"{release['tag']} is already extracted here. Nothing to do - "
                     "tick 'force' to fetch and extract it again.")
            return 0
    if current["free"] is not None:
        job.emit(f"free      {human(current['free'])} on the target filesystem")
        if current["free"] < asset["size"] * 2:
            job.emit("")
            job.emit(f"ERROR: the archive is {human(asset['size'])} and unpacks to "
                     "several times that. There is not enough room.")
            return 1

    archive = DOWNLOAD_DIR / f"{release['tag']}-{asset['name']}"

    job.banner("STEP: download")

    def on_download(done, total, rate, note):
        if note:
            job.emit(f"  {note}")
            return
        pct = int(done * 100 / total) if total else 0
        eta = (total - done) / rate if rate > 0 else 0
        job.emit(f"[{pct:3d}%] {human(done)} of {human(total)}  "
                 f"{human(int(rate))}/s  eta {duration(eta)}")

    try:
        clientdata.download(asset["url"], archive, asset["size"], on_download)
    except clientdata.DataError as exc:
        job.emit(f"ERROR: {exc}")
        job.emit(f"       the partial file is kept at {archive} so a re-run resumes.")
        return 1
    if job.cancel_requested:
        raise Cancelled()

    job.banner("STEP: extract")
    try:
        info = clientdata.inspect_archive(archive)
    except clientdata.DataError as exc:
        job.emit(f"ERROR: {exc}")
        return 1
    job.emit(f"{info['entries']} entries, {human(info['uncompressed'])} unpacked")
    job.emit("top level: " + ", ".join(f"{k} ({v})" for k, v in
                                       sorted(info["top_level"].items(),
                                              key=lambda x: -x[1])))
    job.emit(f"extracting into {dest}")

    def on_extract(files, total_files, done_bytes, total_bytes, rate):
        pct = int(done_bytes * 100 / total_bytes) if total_bytes else 0
        job.emit(f"[{pct:3d}%] {files} of {total_files} files  "
                 f"{human(done_bytes)} of {human(total_bytes)}  {human(int(rate))}/s")

    try:
        result = clientdata.extract(archive, dest, on_extract)
    except clientdata.DataError as exc:
        job.emit(f"ERROR: {exc}")
        return 1
    except OSError as exc:
        job.emit(f"ERROR: {exc}")
        return 1

    clientdata.write_marker(dest, {
        "tag": release["tag"],
        "release_name": release["name"],
        "asset": asset["name"],
        "asset_size": asset["size"],
        "entries": result["entries"],
        "bytes": result["bytes"],
        "extracted_at": now_iso(),
        "instance": job.instance_id,
    })
    job.emit(f"extracted {result['files']} files, {human(result['bytes'])}, "
             f"in {duration(result['seconds'])}")

    job.banner("STEP: clean up")
    if job.opts.get("keep_archive"):
        job.emit(f"keeping {archive} as asked "
                 "(handy when several realms need the same version)")
    else:
        try:
            archive.unlink()
            job.emit(f"removed {archive}")
        except OSError as exc:
            job.emit(f"could not remove {archive}: {exc}")

    after = clientdata.status(dest)
    job.emit("")
    for name, d in after["dirs"].items():
        job.emit(f"    {name:<9} {'present' if d['exists'] else 'missing':<8} "
                 f"{d['entries']} entries")
    if not after["ready"]:
        job.emit("")
        job.emit("WARNING: the required directories still look incomplete.")
        return 1
    job.emit("")
    job.emit(f"{release['tag']} is in place. The worldserver reads DataDir at "
             "start-up only, so restart it to pick this up.")
    return 0


STEP_FUNCS = {
    "pull": do_pull,
    "clean": do_clean,
    "patch": do_patch,
    "cmake": do_cmake,
    "make": do_make,
    "install": do_install,
    "realmconf": do_realmconf,
    "confimport": do_confimport,
    "dbcreate": do_dbcreate,
    "dbwipe": do_dbwipe,
    "realmdb": do_realmdb,
    "clientdata": do_clientdata,
    "charcopy": do_charcopy,
    "dataexport": do_dataexport,
    "dataimport": do_dataimport,
}


def human(n) -> str:
    if n is None:
        return "unknown"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return str(n)


# --------------------------------------------------------------------------
# job manager - one job at a time, server wide
# --------------------------------------------------------------------------


class Manager:
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self.queue: list[Job] = []
        self.running: Job | None = None
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self._load_history()

    def _load_history(self) -> None:
        for meta in sorted(LOG_DIR.glob("*.json"))[-100:]:
            try:
                data = json.loads(meta.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            self.order.append(data["id"])
            self.jobs[data["id"]] = _HistoricJob(data)

    def submit(self, inst: dict, steps: list[str], opts: dict) -> Job:
        job = Job(inst, steps, opts)
        with self.lock:
            self.jobs[job.id] = job
            self.order.append(job.id)
            self.queue.append(job)
            start_now = self.running is None
        if start_now:
            self._pump()
        else:
            job.emit("queued - another build is running")
        return job

    def _pump(self) -> None:
        with self.lock:
            if self.running is not None or not self.queue:
                return
            job = self.queue.pop(0)
            self.running = job
        threading.Thread(target=self._run, args=(job,), daemon=True).start()

    def _run(self, job: Job) -> None:
        job.status = "running"
        job.started = now_iso()
        try:
            job._fh = job.log_path.open("a", buffering=1)
        except OSError:
            job._fh = None
        t0 = time.time()
        job.emit(f"acbuild job {job.id}")
        job.emit(f"instance : {job.instance_id}  ({job.instance['label']})")
        job.emit(f"source   : {job.instance['source']}")
        job.emit(f"build    : {job.instance['build']}")
        job.emit(f"prefix   : {job.instance['install']}")
        job.emit(f"steps    : {', '.join(job.steps)}")
        if job.opts.get("ref"):
            job.emit(f"ref      : {job.opts['ref']}")
        job.emit(f"started  : {job.started}")

        failed = False
        try:
            for step in job.steps:
                job.current = step
                job.step_status[step] = "running"
                job.progress = None
                s0 = time.time()
                job.banner(f"STEP: {STEP_LABELS.get(step, step)}")
                rc = STEP_FUNCS[step](job)
                took = time.time() - s0
                if rc:
                    job.step_status[step] = "failed"
                    job.error = f"step '{step}' failed with exit code {rc}"
                    job.emit(f"** {step} FAILED after {duration(took)} (exit {rc})")
                    failed = True
                    break
                job.step_status[step] = "done"
                job.emit(f"** {step} ok in {duration(took)}")
        except Cancelled:
            job.status = "cancelled"
            if job.current:
                job.step_status[job.current] = "cancelled"
            job.error = "cancelled"
            job.emit("")
            job.emit("** CANCELLED")
        except Exception as exc:  # noqa: BLE001 - surface anything to the log
            job.status = "failed"
            if job.current:
                job.step_status[job.current] = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
            job.emit(f"** INTERNAL ERROR: {job.error}")
            failed = True
        else:
            job.status = "failed" if failed else "success"

        if job.status == "running":
            job.status = "failed" if failed else "success"
        for s, st in job.step_status.items():
            if st == "pending" and job.status != "success":
                job.step_status[s] = "skipped"
        job.current = None
        job.finished = now_iso()
        job.emit("")
        job.emit(f"** job {job.status} in {duration(time.time() - t0)}")
        with job.cv:
            job.cv.notify_all()

        try:
            (LOG_DIR / f"{job.id}.json").write_text(json.dumps(job.summary(), indent=1))
        except OSError:
            pass
        if job._fh:
            job._fh.close()
            job._fh = None
        _size_cache.clear()
        invalidate_status()

        with self.lock:
            self.running = None
        self._pump()

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            if not isinstance(job, Job):
                return False
            if job in self.queue:
                self.queue.remove(job)
                job.status = "cancelled"
                job.finished = now_iso()
                job.emit("** cancelled before it started")
                return True
        if job.status == "running":
            job.emit("** cancel requested")
            threading.Thread(target=job.kill, daemon=True).start()
            return True
        return False

    def recent(self, n=25) -> list[dict]:
        with self.lock:
            ids = self.order[-n:][::-1]
            return [self.jobs[i].summary() for i in ids if i in self.jobs]


class _HistoricJob:
    """A finished job recovered from disk after a server restart."""

    def __init__(self, data: dict):
        self.id = data["id"]
        self.instance_id = data.get("instance", "")
        self.instance = {"label": data.get("label", ""), "id": self.instance_id}
        self._data = data
        self.status = data.get("status", "unknown")
        self.log_path = LOG_DIR / f"{self.id}.log"
        self.cv = threading.Condition()
        self._lines = None

    @property
    def lines(self):
        if self._lines is None:
            try:
                self._lines = self.log_path.read_text(errors="replace").splitlines()
            except OSError:
                self._lines = []
        return self._lines

    def wait_for_lines(self, index, timeout):
        return

    def summary(self):
        d = dict(self._data)
        d["historic"] = True
        return d


def duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


MANAGER = Manager()


# --------------------------------------------------------------------------
# http
# --------------------------------------------------------------------------

TOKEN = ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "acbuild"

    def log_message(self, fmt, *args):
        if os.environ.get("ACBUILD_ACCESS_LOG"):
            sys.stderr.write(f"{self.address_string()} - {fmt % args}\n")

    # -- helpers ----------------------------------------------------------
    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, ctype: str, filename: str):
        """Stream a file out, so a bundle does not have to fit in memory."""
        try:
            size = path.stat().st_size
            handle = open(path, "rb")
        except OSError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        with handle:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition",
                             f'attachment; filename="{filename}"')
            self.end_headers()
            try:
                shutil.copyfileobj(handle, self.wfile, 1 << 20)
            except (BrokenPipeError, ConnectionResetError):
                pass          # the browser went away mid-download

    def send_bytes(self, body: bytes, ctype: str, status=200, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return {}

    def authorised(self, query) -> bool:
        if not TOKEN:
            return True
        supplied = (query.get("token", [""])[0]
                    or self.headers.get("X-Acbuild-Token", ""))
        if supplied and secrets.compare_digest(supplied, TOKEN):
            return True
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "acbuild_token" and secrets.compare_digest(v, TOKEN):
                return True
        return False

    # -- routing ----------------------------------------------------------
    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        path = url.path
        if not self.authorised(query):
            self.send_bytes(b"unauthorised - append ?token=...", "text/plain", 401)
            return
        cookie_hdr = {}
        if TOKEN and query.get("token"):
            cookie_hdr["Set-Cookie"] = f"acbuild_token={TOKEN}; Path=/; SameSite=Strict"

        try:
            if path == "/" or path == "/index.html":
                self.serve_static("index.html", extra=cookie_hdr)
            elif path.startswith("/static/"):
                self.serve_static(path[len("/static/"):])
            elif path == "/api/state":
                self.api_state()
            elif path == "/api/jobs":
                self.send_json({"jobs": MANAGER.recent()})
            elif path == "/api/config":
                self.api_config_get()
            elif path == "/api/realms":
                self.send_json(build_realm_plan())
            elif path == "/api/realms/export":
                self.api_realm_export(query)
            elif path == "/api/secrets":
                self.send_json(secrets_status(load_secrets()))
            elif path == "/api/services":
                self.send_json(services_payload_shared())
            elif path == "/api/conf":
                self.api_conf_get(query)
            elif path == "/api/conf/files":
                self.api_conf_list(query)
            elif path == "/api/console":
                self.api_console_get(query)
            elif path == "/api/clientdata":
                self.api_clientdata()
            elif path == "/api/versions":
                self.api_versions(query)
            elif path == "/api/patches":
                self.api_patches(query)
            elif path == "/api/motd":
                self.send_json(motd_read(query.get("instance", [""])[0]))
            elif path == "/api/motd/commands":
                self.api_motd_commands(query)
            elif path == "/api/portal":
                result = portal_overview()
                self.send_json(result, 200 if "error" not in result else 409)
            elif path == "/api/data":
                self.api_data_overview(query)
            elif path == "/api/data/download":
                self.api_data_download(query)
            elif path == "/api/clientdata/releases":
                self.api_clientdata_releases(query)
            elif re.fullmatch(r"/api/jobs/[\w.-]+", path):
                self.api_job(path.rsplit("/", 1)[1], query)
            elif re.fullmatch(r"/api/jobs/[\w.-]+/events", path):
                self.api_events(path.split("/")[3], query)
            elif re.fullmatch(r"/api/jobs/[\w.-]+/raw", path):
                self.api_raw(path.split("/")[3])
            else:
                self.send_json({"error": "not found"}, 404)
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            self.send_json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if not self.authorised(query):
            self.send_json({"error": "unauthorised"}, 401)
            return
        path = url.path
        # Any POST may change what the cards show. Dropping the shared status
        # before and after means the refresh that follows is never served an
        # answer worked out before the change.
        invalidate_status()
        try:
            if path == "/api/jobs":
                self.api_submit()
            elif re.fullmatch(r"/api/jobs/[\w.-]+/cancel", path):
                ok = MANAGER.cancel(path.split("/")[3])
                self.send_json({"cancelled": ok}, 200 if ok else 409)
            elif re.fullmatch(r"/api/instances/[\w.-]+/fetch", path):
                self.api_fetch(path.split("/")[3])
            elif path == "/api/config":
                self.api_config_save()
            elif path == "/api/config/probe":
                self.send_json(probe_path(self.read_json().get("path", "")))
            elif path == "/api/config/probe-remote":
                self.send_json(probe_remote(self.read_json().get("url", "")))
            elif path == "/api/config/probe-target":
                self.send_json(probe_target(self.read_json().get("path", "")))
            elif path == "/api/config/restore":
                self.api_config_restore()
            elif path == "/api/secrets":
                self.api_secrets_save()
            elif path == "/api/db/test":
                self.api_db_test()
            elif path == "/api/realms/reset-flags":
                self.api_reset_flags()
            elif path == "/api/realms/wipe-preview":
                self.api_wipe_preview()
            elif path == "/api/realms/import/preview":
                self.api_realm_import_preview()
            elif path == "/api/realms/import":
                self.api_realm_import()
            elif path == "/api/config/autoname":
                self.api_autoname()
            elif path == "/api/characters":
                self.send_json(list_characters(
                    (self.read_json().get("instance") or "").strip()))
            elif path == "/api/versions/capture":
                self.api_versions_capture()
            elif path == "/api/patches":
                self.api_patches_save()
            elif path == "/api/versions/compare":
                self.api_versions_compare()
            elif path == "/api/versions/delete":
                self.api_versions_delete()
            elif path == "/api/motd":
                body = self.read_json()
                result = motd_write((body.get("instance") or "").strip(),
                                    body.get("text") or "")
                self.send_json(result, 200 if result.get("ok") else 400)
            elif path == "/api/data/import/preview":
                self.api_data_import_preview()
            elif path == "/api/data/delete":
                self.api_data_delete()
            elif path == "/api/data/upload":
                self.api_data_upload(query)
            elif path == "/api/characters/slots":
                body = self.read_json()
                self.send_json(account_slots(
                    (body.get("instance") or "").strip(),
                    (body.get("account") or "").strip()))
            elif path == "/api/modules/preview":
                self.api_module_preview()
            elif path == "/api/modules/delete":
                self.api_module_delete()
            elif path == "/api/db/admin-bootstrap":
                self.api_admin_bootstrap()
            elif path == "/api/conf":
                self.api_conf_save()
            elif path == "/api/conf/sync":
                self.api_conf_sync()
            elif path == "/api/conf/copy":
                self.api_conf_copy()
            elif path == "/api/console":
                self.api_console_send()
            elif path == "/api/accounts":
                self.api_account_create()
            elif path == "/api/accounts/gmlevel":
                self.api_account_gmlevel()
            elif path == "/api/accounts/info":
                self.api_account_info()
            elif re.fullmatch(r"/api/portal/[a-z-]+", path):
                result, status = portal_action(path.rsplit("/", 1)[1], self.read_json())
                self.send_json(result, status)
            elif re.fullmatch(r"/api/services/[\w.-]+/(start|stop|restart)", path):
                parts = path.split("/")
                self.api_service_action(parts[3], parts[4])
            else:
                self.send_json({"error": "not found"}, 404)
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            self.send_json({"error": f"{type(exc).__name__}: {exc}"}, 500)
        finally:
            invalidate_status()

    # -- endpoints --------------------------------------------------------
    def serve_static(self, rel: str, extra=None):
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR.resolve() not in target.parents or not target.is_file():
            self.send_bytes(b"not found", "text/plain", 404)
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
        }.get(target.suffix, "application/octet-stream")
        self.send_bytes(target.read_bytes(), ctype, extra=extra)

    def api_state(self):
        try:
            cfg = load_config()
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        running = MANAGER.running
        self.send_json(
            {
                "now": now_iso(),
                "host": os.uname().nodename,
                "cpus": os.cpu_count(),
                "instances": instances_state_shared(cfg),
                "jobs": MANAGER.recent(),
                "running": running.id if running else None,
                "queued": [j.id for j in MANAGER.queue],
            }
        )

    def api_job(self, job_id, query):
        job = MANAGER.jobs.get(job_id)
        if not job:
            self.send_json({"error": "no such job"}, 404)
            return
        start = int(query.get("from", ["0"])[0])
        lines = job.lines[start:]
        payload = job.summary()
        payload["from"] = start
        payload["log"] = lines
        payload["next"] = start + len(lines)
        self.send_json(payload)

    def api_raw(self, job_id):
        job = MANAGER.jobs.get(job_id)
        if not job:
            self.send_bytes(b"no such job", "text/plain", 404)
            return
        body = ("\n".join(job.lines) + "\n").encode(errors="replace")
        self.send_bytes(
            body, "text/plain; charset=utf-8",
            extra={"Content-Disposition": f'attachment; filename="{job_id}.log"'},
        )

    def api_events(self, job_id, query):
        job = MANAGER.jobs.get(job_id)
        if not job:
            self.send_json({"error": "no such job"}, 404)
            return
        index = int(query.get("from", ["0"])[0])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        deadline = time.time() + 3600
        try:
            while time.time() < deadline:
                lines = job.lines[index:]
                if lines:
                    index += len(lines)
                    self.sse({"type": "log", "lines": lines, "next": index})
                summary = job.summary()
                self.sse({"type": "status", "job": summary})
                if summary["status"] in ("success", "failed", "cancelled") and not job.lines[index:]:
                    self.sse({"type": "end"})
                    return
                job.wait_for_lines(index, 1.0)
        except (BrokenPipeError, ConnectionResetError):
            return

    def sse(self, obj):
        self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")
        self.wfile.flush()

    def api_submit(self):
        body = self.read_json()
        try:
            cfg = load_config()
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        inst = cfg["instances"].get(body.get("instance", ""))
        if not inst:
            self.send_json({"error": "unknown instance"}, 400)
            return
        steps = [s for s in STEP_ORDER if s in set(body.get("steps") or [])]
        if not steps:
            self.send_json({"error": "no steps selected"}, 400)
            return
        opts = {
            "ref": (body.get("ref") or "").strip(),
            "module_refs": body.get("module_refs") or {},
            "discard_local": bool(body.get("discard_local")),
            "jobs": int(body.get("jobs") or inst["jobs"]),
            "tag": (body.get("tag") or "").strip(),
            "keep_archive": bool(body.get("keep_archive")),
            "force": bool(body.get("force")),
            "drop_user": bool(body.get("drop_user")),
            "confirm": (body.get("confirm") or "").strip(),
            "include_auth": bool(body.get("include_auth")),
            "backup": bool(body.get("backup")),
            "character": (body.get("character") or "").strip(),
            "target_instance": (body.get("target_instance") or "").strip(),
            "new_name": (body.get("new_name") or "").strip(),
            "account": (body.get("account") or "").strip(),
            "components": [str(c) for c in (body.get("components") or [])],
            "bundle": (body.get("bundle") or "").strip(),
            "skip_backup": bool(body.get("skip_backup")),
            "keep_extra_tables": bool(body.get("keep_extra_tables")),
        }
        job = MANAGER.submit(inst, steps, opts)
        self.send_json({"job": job.summary()}, 202)

    def api_config_get(self):
        text = CONFIG_PATH.read_text() if CONFIG_PATH.is_file() else "{}"
        try:
            parsed = json.loads(text)
            errors = validate_config_dict(parsed)
        except json.JSONDecodeError as exc:
            parsed, errors = None, [f"JSON syntax error at line {exc.lineno}: {exc.msg}"]
        self.send_json({
            "path": str(CONFIG_PATH),
            "text": text,
            "config": parsed,
            "errors": errors,
            "backups": list_backups(),
            "cpus": os.cpu_count(),
            "running": MANAGER.running.instance_id if MANAGER.running else None,
        })

    def api_config_save(self):
        body = self.read_json()
        if "text" in body:
            text = body["text"]
        elif "config" in body:
            text = json.dumps(body["config"], indent=2)
        else:
            self.send_json({"error": "send either 'text' or 'config'"}, 400)
            return
        errors = save_config_text(text)
        if errors:
            self.send_json({"ok": False, "errors": errors}, 400)
            return
        cfg = load_config()
        self.send_json({
            "ok": True,
            "text": CONFIG_PATH.read_text(),
            "config": json.loads(CONFIG_PATH.read_text()),
            "backups": list_backups(),
            "instances": [i["id"] for i in cfg["instances"].values()],
        })

    def api_config_restore(self):
        name = self.read_json().get("name", "")
        if not re.fullmatch(r"instances-[\d-]+\.json", name or ""):
            self.send_json({"error": "not a backup name"}, 400)
            return
        src = CONFIG_BACKUPS / name
        if not src.is_file():
            self.send_json({"error": "no such backup"}, 404)
            return
        errors = save_config_text(src.read_text())
        if errors:
            self.send_json({"ok": False, "errors": errors}, 400)
            return
        self.send_json({"ok": True, "text": CONFIG_PATH.read_text(),
                        "config": json.loads(CONFIG_PATH.read_text()),
                        "backups": list_backups()})

    def api_secrets_save(self):
        body = self.read_json()
        sec = load_secrets()
        for field in ("db_password", "admin_user", "admin_password"):
            if field not in body:
                continue
            value = body[field]
            if value is None or value == "":
                sec.pop(field, None)      # explicit clear
            else:
                sec[field] = str(value)
        per_instance = body.get("instances")
        if isinstance(per_instance, dict):
            current = dict(sec.get("instances") or {})
            for inst_id, entry in per_instance.items():
                if not isinstance(entry, dict):
                    continue
                bucket = dict(current.get(inst_id) or {})
                for pool, value in entry.items():
                    if pool not in realms.POOLS:
                        continue
                    if value is None or value == "":
                        bucket.pop(pool, None)
                    else:
                        bucket[pool] = str(value)
                if bucket:
                    current[inst_id] = bucket
                else:
                    current.pop(inst_id, None)
            if current:
                sec["instances"] = current
            else:
                sec.pop("instances", None)

        pools = body.get("db_passwords")
        if isinstance(pools, dict):
            current = dict(sec.get("db_passwords") or {})
            for pool, value in pools.items():
                if pool not in realms.POOLS:
                    continue
                if value is None or value == "":
                    current.pop(pool, None)
                else:
                    current[pool] = str(value)
            if current:
                sec["db_passwords"] = current
            else:
                sec.pop("db_passwords", None)
        try:
            save_secrets(sec)
        except OSError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        self.send_json({"ok": True, **secrets_status(sec)})

    def api_db_test(self):
        """Check both accounts and report what each one can actually do."""
        body = self.read_json()
        raw = load_raw_config()
        auth = realms.auth_settings(raw)
        sec = load_secrets()
        # let the dialog test a password before storing it
        if body.get("db_password"):
            sec = {**sec, "db_password": body["db_password"]}
        if body.get("admin_password"):
            sec = {**sec, "admin_password": body["admin_password"]}
        if body.get("admin_user"):
            sec = {**sec, "admin_user": body["admin_user"]}

        if not mysql_available():
            self.send_json({"error": "the mysql client is not installed"}, 400)
            return

        candidates = []
        for pool in realms.POOLS:
            user = realms.pool_user(auth, pool)
            password = realms.pool_password(sec, pool)
            candidates.append((
                f"{pool} ({realms.POOL_CONF_KEY[pool]})",
                {"host": auth["host"], "port": auth["port"],
                 "user": user, "password": password} if user and password else None))
        # Also the accounts each install actually resolves to. Without this a
        # setup whose pools are entirely per-install reads as "no credentials"
        # while working perfectly.
        try:
            ctx = realm_context()
            for entry in ctx["entries"]:
                for pool, (user, password) in ctx["creds"][entry["id"]].items():
                    if not user or not password:
                        continue
                    candidates.append((f"{entry['id']} · {pool}",
                                       {"host": auth["host"], "port": auth["port"],
                                        "user": user, "password": password}))
        except ConfigError:
            pass
        candidates.append(("admin", mysql_creds(auth, sec, admin=True)
                           if sec.get("admin_password") else None))

        # identical accounts only need testing once
        seen = set()
        results = []
        for label, creds in candidates:
            if not creds:
                results.append({"account": label, "configured": False})
                continue
            fingerprint = (creds["user"], creds["password"])
            if fingerprint in seen:
                results.append({"account": label, "configured": True,
                                "user": creds["user"], "same_as_above": True})
                continue
            seen.add(fingerprint)
            rc, out, err = mysql_exec("SELECT VERSION();", creds, timeout=15)
            entry = {"account": label, "configured": True, "user": creds["user"],
                     "ok": rc == 0,
                     "error": redact(err, mask_values(sec, raw)) if rc else "",
                     "explain": explain_mysql_error(err, creds["user"]) if rc else []}
            if rc == 0:
                entry["version"] = (out or "").splitlines()[-1] if out else ""
                rc2, dbs, _ = mysql_exec("SHOW DATABASES;", creds, timeout=15)
                names = [d for d in (dbs or "").splitlines()[1:] if d]
                entry["databases"] = names
                entry["auth_db_exists"] = auth["auth_db"] in names
                if entry["auth_db_exists"]:
                    rc3, cnt, _ = mysql_exec(
                        "SELECT COUNT(*) FROM information_schema.tables WHERE "
                        f"table_schema = '{auth['auth_db']}' AND table_name = 'realmlist';",
                        creds, timeout=15)
                    entry["realmlist_exists"] = (cnt or "").strip().endswith("1")
            results.append(entry)
        self.send_json({"results": results, "auth": auth})

    def api_admin_bootstrap(self):
        """Generate an admin account acbuild can actually use.

        The password is stored here so the panel is ready the moment the
        command has been run; the SQL is handed back to run as root, because
        that one step is the only thing acbuild genuinely cannot do for itself.
        """
        body = self.read_json()
        raw = load_raw_config()
        auth = realms.auth_settings(raw)
        user = (body.get("user") or "acbuild_admin").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", user):
            self.send_json({"error": "user may only contain letters, digits, "
                                     "'.', '-' and '_'"}, 400)
            return
        password = body.get("password") or secrets.token_urlsafe(18)
        host = realms.grant_host(auth)
        sql = admin_bootstrap_sql(user, password, host)

        sec = load_secrets()
        sec["admin_user"] = user
        sec["admin_password"] = password
        try:
            save_secrets(sec)
        except OSError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        # Also drop it in a 0600 file: running `sudo mysql < file` keeps the
        # password out of shell history and out of the process list.
        script = APP_DIR / "admin-bootstrap.sql"
        try:
            script.write_text(sql)
            os.chmod(script, 0o600)
            script_path = str(script)
        except OSError:
            script_path = ""

        self.send_json({
            "ok": True,
            "user": user,
            "host": host,
            "sql": sql,
            "script": script_path,
            "command": (f"sudo mysql < {script_path}" if script_path
                        else "sudo mysql <<'SQL'\n" + sql + "SQL"),
            "note": ("Run that as root once. The password is already stored in "
                     "secrets.json, so Test connection will work straight after. "
                     "Delete the file afterwards - it holds the password in clear."),
            **secrets_status(sec),
        })

    def api_autoname(self):
        """Give every realm collision-free database names derived from its id.

        `apply` false previews; true writes the config. Renaming here only
        changes which database a server will use - it does not rename an
        existing database, so anything already imported stays where it was.
        """
        body = self.read_json()
        ctx = realm_context()
        plan = realms.autoname_plan(ctx["entries"])
        if not body.get("apply"):
            self.send_json({"plan": plan,
                            "changes": sum(len(p["changes"]) for p in plan)})
            return

        raw = load_raw_config()
        by_id = {p["id"]: p for p in plan}
        for inst in raw.get("instances", []):
            entry = by_id.get(inst.get("id"))
            if not entry:
                continue
            inst.setdefault("realm", {})
            inst["realm"].update(entry["proposed"])
        errors = save_config_text(json.dumps(raw, indent=2))
        if errors:
            self.send_json({"ok": False, "errors": errors}, 400)
            return
        self.send_json({"ok": True, "plan": plan,
                        "changes": sum(len(p["changes"]) for p in plan)})

    def api_realm_export(self, query):
        instance = query.get("instance", [""])[0]
        try:
            bundle = build_export(instance)
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 404)
            return
        masks = mask_values(load_secrets(), load_raw_config())
        text = json.dumps(bundle, indent=2)
        # belt and braces: the bundle is built to exclude credentials, but it is
        # about to leave the machine, so it is checked rather than trusted
        leaked = [m for m in masks if m and m in text]
        if leaked:
            self.send_json({"error": "refusing to export: the bundle contains a "
                                     "stored password, which is a bug - please report "
                                     "it rather than working around it"}, 500)
            return
        try:
            EXPORTS.mkdir(parents=True, exist_ok=True)
            name = f"{instance}-{time.strftime('%Y%m%d-%H%M%S')}.acbuild.json"
            (EXPORTS / name).write_text(text + "\n")
            saved = str(EXPORTS / name)
        except OSError:
            saved = ""
        if query.get("download", [""])[0] not in ("", "0", "false"):
            self.send_bytes(
                (text + "\n").encode(), "application/json",
                extra={"Content-Disposition":
                       f'attachment; filename="{instance}.acbuild.json"'})
            return
        self.send_json({"bundle": bundle, "saved": saved, "filename": name})

    def api_realm_import_preview(self):
        body = self.read_json()
        bundle = body.get("bundle")
        if isinstance(bundle, str):
            try:
                bundle = json.loads(bundle)
            except json.JSONDecodeError as exc:
                self.send_json({"error": f"that is not valid JSON: {exc}"}, 400)
                return
        plan = plan_import(bundle or {}, body.get("id", ""), body.get("source", ""))
        if plan.get("error"):
            self.send_json(plan, 400)
            return
        self.send_json(plan)

    def api_realm_import(self):
        body = self.read_json()
        bundle = body.get("bundle")
        if isinstance(bundle, str):
            try:
                bundle = json.loads(bundle)
            except json.JSONDecodeError as exc:
                self.send_json({"error": f"that is not valid JSON: {exc}"}, 400)
                return
        plan = plan_import(bundle or {}, body.get("id", ""), body.get("source", ""))
        if plan.get("error"):
            self.send_json(plan, 400)
            return
        if not plan["ok"]:
            self.send_json({"error": "; ".join(plan["warnings"]), "plan": plan}, 409)
            return
        result = apply_import(bundle, plan)
        if not result.get("ok"):
            self.send_json(result, 400)
            return
        self.send_json({**result, "plan": plan})

    def api_patches(self, query):
        """The patches on offer and which of them one install has selected."""
        try:
            inst = load_config()["instances"].get(query.get("instance", [""])[0])
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        if not inst:
            self.send_json({"error": "unknown instance"}, 404)
            return
        self.send_json(patch_listing(inst))

    def api_patches_save(self):
        """Replace one install's selection. Nothing in its tree changes here:
        the Apply patches build step is what puts patches in and takes them out."""
        body = self.read_json()
        files = body.get("selected")
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            self.send_json({"error": "'selected' must be a list of patch files"}, 400)
            return
        errors = save_patch_selection(str(body.get("instance") or ""), files)
        if errors:
            self.send_json({"error": "; ".join(errors)}, 400)
            return
        invalidate_status()
        inst = load_config()["instances"][body["instance"]]
        self.send_json(patch_listing(inst))

    def api_versions(self, query):
        """The commits an install is on now, plus the saved sets."""
        instance = query.get("instance", [""])[0]
        out = {"sets": list_version_sets(),
               "instances": list(load_config()["instances"])}
        if instance:
            try:
                out["snapshot"] = version_snapshot(instance)
            except ConfigError as exc:
                self.send_json({"error": str(exc)}, 404)
                return
        self.send_json(out)

    def api_versions_capture(self):
        """Save what an install is on right now, under a name."""
        body = self.read_json()
        instance = (body.get("instance") or "").strip()
        try:
            snapshot = version_snapshot(instance)
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 404)
            return
        name = (body.get("name") or "").strip() or \
            f"{instance}-{time.strftime('%Y%m%d-%H%M%S')}"
        result = save_version_set(name, {**snapshot, "set_name": name})
        if result.get("error"):
            self.send_json(result, 400)
            return
        self.send_json({**result, "snapshot": snapshot})

    def api_versions_compare(self):
        """What the target would move to, to match the source.

        The source is either another installation (live) or a saved set.
        """
        body = self.read_json()
        target = (body.get("to") or "").strip()
        from_instance = (body.get("from_instance") or "").strip()
        from_set = (body.get("from_set") or "").strip()
        if from_set:
            source = read_version_set(from_set)
            if not source.get("error"):
                source["set_name"] = from_set
        elif from_instance:
            try:
                source = version_snapshot(from_instance)
            except ConfigError as exc:
                self.send_json({"error": str(exc)}, 404)
                return
        else:
            self.send_json({"error": "give a source: from_instance or from_set"}, 400)
            return
        if source.get("error"):
            self.send_json(source, 404)
            return
        result = version_compare(source, target)
        self.send_json(result, 400 if result.get("error") else 200)

    def api_versions_delete(self):
        body = self.read_json()
        safe = Path((body.get("name") or "")).name
        path = VERSION_SETS / (safe + VERSION_SET_SUFFIX)
        if not safe or not path.is_file():
            self.send_json({"error": "no such version set"}, 404)
            return
        try:
            path.unlink()
        except OSError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        self.send_json({"ok": True, "removed": safe})

    def api_motd_commands(self, query):
        """What commands this install's modules add, read from their sources."""
        instance = query.get("instance", [""])[0]
        ctx = realm_context()
        entry = next((e for e in ctx["entries"] if e["id"] == instance), None)
        inst = ctx["cfg"]["instances"].get(instance)
        if not entry or not inst:
            self.send_json({"error": "unknown installation"}, 404)
            return
        modules_dir = Path(inst["source"]) / "modules"
        summary = modcommands.summarise(modules_dir)
        self.send_json({
            "instance": instance,
            "modules_dir": str(modules_dir),
            "draft": modcommands.draft_motd(modules_dir, entry["realm"]["name"]),
            **summary,
        })

    def api_data_overview(self, query):
        """What this realm's databases are, and which bundles are on disk."""
        instance = query.get("instance", [""])[0]
        ctx = realm_context()
        entry = next((e for e in ctx["entries"] if e["id"] == instance), None)
        out = {
            "bundles": dbdata.list_bundles(DATA_EXPORTS)
                       + dbdata.list_bundles(IMPORTS),
            "missing_tools": dbdata.tools_present(),
            "have_admin": bool(ctx["sec"].get("admin_password")),
            "exports_dir": str(DATA_EXPORTS),
            "imports_dir": str(IMPORTS),
        }
        if not entry:
            out["error"] = "unknown installation"
            self.send_json(out, 404 if instance else 200)
            return
        inst = ctx["cfg"]["instances"][instance]
        components = data_components(ctx, entry, inst)
        admin = mysql_creds(ctx["auth"], ctx["sec"], admin=True)
        sizes = (database_sizes(admin, [c["database"] for c in components])
                 if admin and ctx["sec"].get("admin_password") else {})
        for comp in components:
            comp.update(sizes.get(comp["database"], {"exists": False, "tables": 0,
                                                     "bytes": 0}))
        out.update({
            "instance": instance,
            "realm": {"id": entry["realm"]["id"], "name": entry["realm"]["name"]},
            "components": components,
        })
        self.send_json(out)

    def api_data_download(self, query):
        name = query.get("name", [""])[0]
        path = resolve_bundle(name)
        if not path:
            self.send_json({"error": "no such bundle"}, 404)
            return
        self.send_file(path, "application/x-tar", path.name)

    def api_data_delete(self):
        body = self.read_json()
        path = resolve_bundle(body.get("name") or "")
        if not path:
            self.send_json({"error": "no such bundle"}, 404)
            return
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        self.send_json({"ok": True, "removed": path.name, "bytes": size})

    def api_data_upload(self, query):
        """Take a bundle uploaded from a browser into imports/.

        The body is the tar itself rather than a multipart form: there is no
        form library in the stdlib worth the trouble, and the browser can send
        the file as the raw body just as easily.
        """
        name = Path(query.get("name", [""])[0]).name
        if not name.endswith(dbdata.BUNDLE_SUFFIX):
            self.send_json({"error": f"a bundle's name has to end in "
                                     f"{dbdata.BUNDLE_SUFFIX}"}, 400)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self.send_json({"error": "no body"}, 400)
            return
        IMPORTS.mkdir(parents=True, exist_ok=True)
        dest = IMPORTS / name
        if dest.exists():
            self.send_json({"error": f"{name} is already in imports/"}, 409)
            return
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            remaining = length
            with open(tmp, "wb") as out:
                while remaining > 0:
                    block = self.rfile.read(min(1 << 20, remaining))
                    if not block:
                        break
                    out.write(block)
                    remaining -= len(block)
            if remaining:
                tmp.unlink(missing_ok=True)
                self.send_json({"error": "the upload was cut short"}, 400)
                return
            manifest = dbdata.read_manifest(tmp)
            if manifest.get("error"):
                tmp.unlink(missing_ok=True)
                self.send_json({"error": manifest["error"]}, 400)
                return
            tmp.replace(dest)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            self.send_json({"error": str(exc)}, 500)
            return
        self.send_json({"ok": True, "name": name, "bytes": dest.stat().st_size,
                        "manifest": manifest})

    def api_data_import_preview(self):
        """What a restore would do, without doing any of it."""
        body = self.read_json()
        instance = (body.get("instance") or "").strip()
        path = resolve_bundle(body.get("bundle") or "")
        if not path:
            self.send_json({"error": "no such bundle"}, 404)
            return
        manifest = dbdata.read_manifest(path)
        if manifest.get("error"):
            self.send_json({"error": manifest["error"]}, 400)
            return

        ctx = realm_context()
        entry = next((e for e in ctx["entries"] if e["id"] == instance), None)
        if not entry:
            self.send_json({"error": "unknown installation"}, 404)
            return
        inst = ctx["cfg"]["instances"][instance]
        available = {c["pool"]: c for c in data_components(ctx, entry, inst)}
        admin = mysql_creds(ctx["auth"], ctx["sec"], admin=True)
        sizes = (database_sizes(admin, [c["database"] for c in available.values()])
                 if admin and ctx["sec"].get("admin_password") else {})

        mapping, blockers, warnings = [], [], []
        if manifest.get("acbuild_data") != dbdata.BUNDLE_FORMAT:
            blockers.append(f"this bundle is format {manifest.get('acbuild_data')!r}, "
                            f"and this acbuild reads {dbdata.BUNDLE_FORMAT}")
        for comp in manifest.get("components", []):
            target = available.get(comp["pool"])
            info = sizes.get(target["database"], {}) if target else {}
            mapping.append({
                "pool": comp["pool"],
                "from_database": comp["database"],
                "to_database": target["database"] if target else "",
                "shared": bool(target and target["shared"]),
                "gz_bytes": comp.get("gz_bytes", 0),
                "sql_bytes": comp.get("sql_bytes", 0),
                "source_tables": comp.get("tables", 0),
                "target_tables": info.get("tables", 0),
                "target_bytes": info.get("bytes", 0),
                "target_exists": bool(info.get("exists")),
                "mappable": bool(target),
            })
            if not target:
                warnings.append(f"this realm has no {comp['pool']} database, so that "
                                "component cannot be restored here")
            elif not info.get("exists"):
                warnings.append(f"{target['database']} does not exist yet - run "
                                "'Create databases and users' before restoring")
            if target and target["shared"]:
                warnings.append("the auth database is shared by every realm on this "
                                "box: restoring it replaces all accounts and the "
                                "realm list for all of them")

        if not admin or not ctx["sec"].get("admin_password"):
            blockers.append("restoring needs the admin database account - set one "
                            "under Config > Database")
        missing = dbdata.tools_present()
        if missing:
            blockers.append(f"{' and '.join(missing)} is not installed")

        running = []
        shared_here = any(m["shared"] for m in mapping)
        for sp in service_specs():
            if sp["instance"] != instance and not (shared_here and sp["kind"] == "auth"):
                continue
            st = services.status(sp, SERVICE_HANDLES.get(sp["key"]),
                                 read_conf=realms.read_conf)
            if st["state"] in ("running", "stopping"):
                running.append(f"{sp['name']} for {sp['instance']} is {st['state']}")
        if running:
            blockers.append("stop these first: " + "; ".join(running))

        core = git_info(Path(inst["source"]), inst.get("branch", ""))
        src = manifest.get("source", {})
        drift = ""
        if src.get("core_commit") and core.get("short") != src.get("core_commit"):
            drift = (f"the bundle came from core {src['core_commit']}, this install "
                     f"is on {core.get('short')} - the updater will bring the "
                     "restored data forward on next start")

        self.send_json({
            "bundle": path.name,
            "bytes": path.stat().st_size,
            "manifest": manifest,
            "instance": instance,
            "realm": {"id": entry["realm"]["id"], "name": entry["realm"]["name"]},
            "mapping": mapping,
            "blockers": blockers,
            "warnings": sorted(set(warnings)),
            "core_drift": drift,
            "confirm_with": instance,
            "ok": not blockers,
        })

    def api_wipe_preview(self):
        """What a wipe would drop, with sizes - reads only."""
        body = self.read_json()
        ctx = realm_context()
        iid = body.get("instance") or ""
        entry = next((e for e in ctx["entries"] if e["id"] == iid), None)
        if not entry:
            self.send_json({"error": "unknown installation"}, 404)
            return
        try:
            cfg = load_config()
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        inst = cfg["instances"][iid]
        include_auth = bool(body.get("include_auth"))
        targets = wipe_targets(ctx, entry, inst, include_auth)

        admin = mysql_creds(ctx["auth"], ctx["sec"], admin=True)
        sizes = {}
        if admin and ctx["sec"].get("admin_password") and mysql_available():
            sizes = database_sizes(admin, [t["db"] for t in targets])

        blocking = []
        for sp in service_specs():
            if sp["instance"] != iid and not (include_auth and sp["kind"] == "auth"):
                continue
            st = services.status(sp, SERVICE_HANDLES.get(sp["key"]),
                                 read_conf=realms.read_conf)
            if st["state"] in ("running", "stopping"):
                blocking.append({"key": sp["key"], "name": sp["name"],
                                 "state": st["state"], "pid": st["pid"]})

        self.send_json({
            "instance": iid,
            "realm": {"id": entry["realm"]["id"], "name": entry["realm"]["name"]},
            "auth_db": ctx["auth"]["auth_db"],
            "auth_owner": ctx["auth"]["owner"],
            "targets": [{**t, **sizes.get(t["db"], {})} for t in targets],
            "blocking": blocking,
            "has_admin": bool(admin and ctx["sec"].get("admin_password")),
            "dumps_to": str(DB_DUMPS),
        })

    def api_reset_flags(self):
        """The documented fix for a realm stuck invisible at flag 3."""
        ctx = realm_context()
        auth, sec = ctx["auth"], ctx["sec"]
        creds = mysql_creds(auth, sec, admin=True) or mysql_creds(auth, sec)
        if not creds:
            self.send_json({"error": "no database credentials stored"}, 400)
            return
        sql = realms.reset_flags_sql(ctx["entries"])
        rc, out, err = mysql_exec(sql, creds, auth["auth_db"])
        if rc:
            self.send_json({"error": redact(err, ctx["masks"])}, 400)
            return
        rc, rows, _ = mysql_exec("SELECT id, name, flag FROM realmlist ORDER BY id;",
                                 creds, auth["auth_db"])
        self.send_json({"ok": True, "rows": (rows or "").splitlines()})

    def conf_files_for(self, inst: dict) -> list[dict]:
        """Every .conf in this install that ships a .conf.dist beside it.

        Discovered rather than hardcoded, so a module's own config file - the
        playerbots installs have one - is editable the same way as the core's.
        """
        etc = Path(inst["install"]) / "etc"
        out = []
        if not etc.is_dir():
            return out
        for dist in sorted(etc.glob("**/*.conf.dist")):
            live = dist.with_suffix("")
            rel = str(dist.relative_to(etc))[: -len(".dist")]
            out.append({
                "id": rel,
                "name": live.name,
                "path": str(live),
                "dist": str(dist),
                "exists": live.is_file(),
                "module": "modules" in dist.relative_to(etc).parts,
            })
        return out

    def resolve_conf(self, query_or_body) -> tuple[dict, dict] | None:
        """(instance, file entry) for a request, or None when it does not resolve."""
        get = (lambda k: (query_or_body.get(k, [""])[0]
                          if isinstance(query_or_body.get(k), list)
                          else query_or_body.get(k, "")))
        try:
            cfg = load_config()
        except ConfigError:
            return None
        inst = cfg["instances"].get(get("instance"))
        if not inst:
            return None
        wanted = get("file")
        for entry in self.conf_files_for(inst):
            if entry["id"] == wanted:
                return inst, entry
        return None

    def api_conf_list(self, query):
        try:
            cfg = load_config()
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        out = []
        for inst_id, inst in cfg["instances"].items():
            out.append({"instance": inst_id, "label": inst["label"],
                        "files": self.conf_files_for(inst)})
        self.send_json({"instances": out})

    def api_conf_get(self, query):
        resolved = self.resolve_conf(query)
        if not resolved:
            self.send_json({"error": "unknown instance or config file"}, 404)
            return
        inst, entry = resolved
        live, dist = Path(entry["path"]), Path(entry["dist"])
        if not live.is_file():
            self.send_json({"error": f"{live} does not exist yet - run the install step"}, 404)
            return
        try:
            parsed = confparse.parse(live)
            drift = confparse.diff_against_dist(live, dist)
        except OSError as exc:
            self.send_json({"error": str(exc)}, 500)
            return

        masks = mask_values(load_secrets(), load_raw_config())
        dist_parsed = confparse.parse(dist)
        sections = []
        for section in parsed["sections"]:
            options = []
            for o in section["options"]:
                shipped = dist_parsed["options"].get(o["name"], {})
                options.append({
                    "name": o["name"],
                    "value": redact(o["value"], masks),
                    "secret": redact(o["value"], masks) != o["value"],
                    "quoted": o["quoted"],
                    "type": o["type"],
                    "choices": o["choices"],
                    "doc": o["doc"],
                    "default": o.get("default", ""),
                    "min": o.get("min"), "max": o.get("max"),
                    "documented_with": o["documented_with"],
                    "shipped": shipped.get("value"),
                    "obsolete": o["name"] not in dist_parsed["options"]
                                and o["name"] not in dist_parsed["commented_out"],
                    "line": o["line"],
                })
            sections.append({"name": section["name"], "options": options})

        self.send_json({
            "instance": inst["id"], "file": entry["id"], "path": entry["path"],
            "dist": entry["dist"], "count": parsed["count"],
            "sections": sections, "drift": drift,
        })

    def managed_conf_keys(self, inst: dict, file_id: str) -> set:
        """Settings the realm layout owns for this install and file.

        Derived from the realm writer rather than listed by hand, so the two can
        never disagree: whatever `Apply realm config` writes per install is
        exactly what a copy between installs must not touch. Copying RealmID or
        CharacterDatabaseInfo from another realm is how you end up with two
        realms answering as the same one, or sharing a character database.
        """
        try:
            ctx = realm_context()
        except ConfigError:
            return set()
        wanted = ctx["desired"].get(inst["id"]) or {}
        keys = set(wanted.get(file_id, {}))
        if file_id == "authserver.conf":
            keys |= set(wanted.get("authserver.conf", {}))
        return keys

    def api_conf_copy(self):
        """Copy one install's settings for a file onto another install."""
        body = self.read_json()
        try:
            cfg = load_config()
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        source = cfg["instances"].get(body.get("from") or "")
        target = cfg["instances"].get(body.get("to") or "")
        file_id = body.get("file") or ""
        if not source or not target:
            self.send_json({"error": "unknown source or target installation"}, 400)
            return
        if source["id"] == target["id"]:
            self.send_json({"error": "source and target are the same installation"}, 400)
            return

        def entry_for(inst):
            for e in self.conf_files_for(inst):
                if e["id"] == file_id:
                    return e
            return None

        src_entry, dst_entry = entry_for(source), entry_for(target)
        if not src_entry or not dst_entry:
            self.send_json({"error": f"{file_id} is not present on both installations"}, 400)
            return
        if not src_entry["exists"] or not dst_entry["exists"]:
            self.send_json({"error": f"{file_id} has not been installed on both yet"}, 400)
            return

        src = confparse.parse(Path(src_entry["path"]))
        dst = confparse.parse(Path(dst_entry["path"]))
        protected = self.managed_conf_keys(target, file_id)
        keep = body.get("only")
        keep = set(keep) if isinstance(keep, list) else None
        include_managed = bool(body.get("include_managed"))

        masks = mask_values(load_secrets(), load_raw_config())
        changes, skipped_missing, skipped_managed, same = {}, [], [], 0
        for name, o in src["options"].items():
            if name not in dst["options"]:
                skipped_missing.append(name)
                continue
            if dst["options"][name]["raw"] == o["raw"]:
                same += 1
                continue
            if name in protected and not include_managed:
                skipped_managed.append({
                    "name": name,
                    "theirs": redact(o["raw"], masks),
                    "yours": redact(dst["options"][name]["raw"], masks)})
                continue
            if keep is not None and name not in keep:
                continue
            changes[name] = o["raw"]

        preview = [{"name": n,
                    "from": redact(src["options"][n]["raw"], masks),
                    "to": redact(dst["options"][n]["raw"], masks),
                    "section": dst["options"][n]["section"]}
                   for n in sorted(changes)]

        summary = {
            "from": source["id"], "to": target["id"], "file": file_id,
            "identical": same,
            "changes": preview,
            "skipped_missing": skipped_missing,
            "skipped_managed": skipped_managed,
        }
        if not body.get("apply"):
            self.send_json({"preview": True, **summary})
            return
        if not changes:
            self.send_json({"ok": True, "applied": [], **summary})
            return

        backup_dir = CONF_BACKUPS / target["id"]
        backup_dir.mkdir(parents=True, exist_ok=True)
        live = Path(dst_entry["path"])
        backup = backup_dir / f"{live.name}.{time.strftime('%Y%m%d-%H%M%S')}.precopy.bak"
        shutil.copy2(live, backup)
        applied = confparse.set_values(live, changes)
        self.send_json({
            "ok": True, "backup": str(backup),
            "applied": [{**a, "old": redact(a["old"], masks),
                         "new": redact(a["new"], masks)} for a in applied],
            **summary})

    def api_conf_save(self):
        body = self.read_json()
        resolved = self.resolve_conf(body)
        if not resolved:
            self.send_json({"error": "unknown instance or config file"}, 404)
            return
        inst, entry = resolved
        changes = body.get("changes") or {}
        if not isinstance(changes, dict) or not changes:
            self.send_json({"error": "no changes sent"}, 400)
            return

        live, dist = Path(entry["path"]), Path(entry["dist"])
        parsed = confparse.parse(live)
        unknown = [n for n in changes if n not in parsed["options"]]
        if unknown:
            self.send_json({"error": "not options in this file: "
                                     + ", ".join(sorted(unknown)[:5])}, 400)
            return
        # a redacted value coming back would otherwise overwrite a password with
        # bullet characters
        masks = mask_values(load_secrets(), load_raw_config())
        bulleted = [n for n, v in changes.items() if "\u2022" in str(v)]
        if bulleted:
            self.send_json({"error": "these still hold their masked value, so they "
                                     "were not edited: " + ", ".join(bulleted)}, 400)
            return

        backup_dir = CONF_BACKUPS / inst["id"]
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{live.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak"
        shutil.copy2(live, backup)
        try:
            applied = confparse.set_values(live, {k: str(v) for k, v in changes.items()})
        except OSError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        self.send_json({
            "ok": True, "backup": str(backup),
            "applied": [{**a, "old": redact(a["old"], masks),
                         "new": redact(a["new"], masks)} for a in applied],
            "unchanged": sorted(set(changes) - {a["name"] for a in applied}),
        })

    def api_conf_sync(self):
        """Rebuild the live file from the shipped one, keeping current values."""
        body = self.read_json()
        resolved = self.resolve_conf(body)
        if not resolved:
            self.send_json({"error": "unknown instance or config file"}, 404)
            return
        inst, entry = resolved
        live, dist = Path(entry["path"]), Path(entry["dist"])
        try:
            text, info = confparse.rebuild_from_dist(live, dist)
        except OSError as exc:
            self.send_json({"error": str(exc)}, 500)
            return

        masks = mask_values(load_secrets(), load_raw_config())
        summary = {
            "removed": info["removed"],
            "added": info["added"],
            "preserved": len(info["preserved"]),
            "live_count": info["live_count"],
            "dist_count": info["dist_count"],
        }
        if not body.get("apply"):
            self.send_json({"preview": True, **summary})
            return

        backup_dir = CONF_BACKUPS / inst["id"]
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{live.name}.{time.strftime('%Y%m%d-%H%M%S')}.presync.bak"
        shutil.copy2(live, backup)
        tmp = live.with_name(live.name + ".acbuild.tmp")
        with open(tmp, "w", newline="") as fh:
            fh.write(text)
        tmp.replace(live)
        self.send_json({"ok": True, "backup": str(backup), **summary})

    def api_clientdata(self):
        try:
            cfg = load_config()
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        out = []
        for inst_id in cfg["instances"]:
            data_dir = instance_data_dir(inst_id)
            entry = {"instance": inst_id,
                     "label": cfg["instances"][inst_id]["label"],
                     "data_dir": data_dir}
            if data_dir:
                entry.update(clientdata.status(data_dir))
            out.append(entry)
        archives = []
        if DOWNLOAD_DIR.is_dir():
            for f in sorted(DOWNLOAD_DIR.glob("*.zip")):
                archives.append({"name": f.name, "size": f.stat().st_size})
        self.send_json({"instances": out, "archives": archives,
                        "download_dir": str(DOWNLOAD_DIR)})

    def api_clientdata_releases(self, query):
        refresh = query.get("refresh", ["0"])[0] not in ("0", "", "false")
        try:
            self.send_json(clientdata.fetch_releases(
                CACHE_DIR / "client-data-releases.json", refresh=refresh))
        except clientdata.DataError as exc:
            self.send_json({"error": str(exc)}, 502)

    # Anything written to a worldserver's console FIFO is executed by it, so
    # arguments are constrained to what the command parser can actually take:
    # it splits on spaces, and a newline would start a second command.
    ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,16}$")

    def running_world(self, instance_id: str):
        """The worldserver spec for an install, if one is actually running."""
        for sp in world_service_specs():
            if sp["instance"] != instance_id:
                continue
            st = services.status(sp, SERVICE_HANDLES.get(sp["key"]),
                                 read_conf=realms.read_conf)
            return sp, st
        return None, None

    # The secret-command patterns and the two scrubbers moved to common.py so
    # the portal shares them; the aliases keep the call sites below unchanged.
    SECRET_COMMANDS = common.SECRET_COMMANDS
    scrub_console = staticmethod(common.scrub_console)
    mask_secret_line = staticmethod(common.mask_secret_line)

    def run_console(self, sp, command: str, secrets_to_mask, wait: float = 6.0):
        return console_send(sp, command, secrets_to_mask, wait)

    def api_account_create(self):
        body = self.read_json()
        instance = body.get("instance") or ""
        username = (body.get("username") or "").strip()
        password = body.get("password") or ""
        email = (body.get("email") or "").strip()

        if not self.ACCOUNT_NAME_RE.fullmatch(username):
            self.send_json({"error": "the account name may be up to 16 letters, digits, "
                                     "'.', '-' or '_' - the console splits on spaces"}, 400)
            return
        if not password or len(password) > 32 or any(c.isspace() for c in password):
            self.send_json({"error": "the password must be 1-32 characters with no "
                                     "spaces - the console splits on spaces"}, 400)
            return
        if email and (any(c.isspace() for c in email) or len(email) > 64):
            self.send_json({"error": "the email may not contain spaces"}, 400)
            return

        sp, st = self.running_world(instance)
        if not sp:
            self.send_json({"error": "unknown installation"}, 404)
            return
        if st["state"] != "running":
            self.send_json({"error": f"{instance}'s worldserver is not running. "
                                     "Accounts are created by the server itself, so it "
                                     "has to be up."}, 409)
            return

        masks = mask_values(load_secrets(), load_raw_config()) + [password]
        command = f"account create {username} {password}" + (f" {email}" if email else "")
        ok, output, err = self.run_console(sp, command, masks)
        # the CLI echoes what it read, so take the password back out of the log
        scrubbed = self.scrub_console(Path(sp["console"]))
        if not ok:
            self.send_json({"error": err}, 500)
            return

        joined = " ".join(output).lower()
        created = "created" in joined and "already" not in joined
        result = {"ok": created,
                  "command": f"account create {username} \u2022\u2022\u2022\u2022",
                  "output": output, "log_scrubbed": scrubbed}

        level = body.get("gmlevel")
        if created and level not in (None, "", 0, "0"):
            gm = self.set_gmlevel(sp, username, level, body.get("realm_id"), masks)
            result["gmlevel"] = gm
        self.send_json(result, 200 if created else 409)

    def set_gmlevel(self, sp, username, level, realm_id, masks):
        try:
            level = int(level)
        except (TypeError, ValueError):
            return {"ok": False, "error": "gm level must be a number"}
        if not 0 <= level <= 3:
            return {"ok": False,
                    "error": "gm level must be 0-3; 4 is the console's own level and "
                             "the server refuses to grant it"}
        try:
            realm = int(realm_id) if realm_id not in (None, "") else -1
        except (TypeError, ValueError):
            return {"ok": False, "error": "realm id must be a number, or -1 for all realms"}

        command = f"account set gmlevel {username} {level} {realm}"
        ok, output, err = self.run_console(sp, command, masks)
        if not ok:
            return {"ok": False, "error": err}
        joined = " ".join(output).lower()
        return {"ok": "not exist" not in joined and "low" not in joined
                      and "incorrect" not in joined,
                "command": command, "output": output, "level": level, "realm": realm}

    def api_account_gmlevel(self):
        body = self.read_json()
        username = (body.get("username") or "").strip()
        if not self.ACCOUNT_NAME_RE.fullmatch(username):
            self.send_json({"error": "invalid account name"}, 400)
            return
        sp, st = self.running_world(body.get("instance") or "")
        if not sp:
            self.send_json({"error": "unknown installation"}, 404)
            return
        if st["state"] != "running":
            self.send_json({"error": "that worldserver is not running"}, 409)
            return
        masks = mask_values(load_secrets(), load_raw_config())
        result = self.set_gmlevel(sp, username, body.get("gmlevel"),
                                  body.get("realm_id"), masks)
        self.send_json(result, 200 if result.get("ok") else 409)

    def api_account_info(self):
        body = self.read_json()
        username = (body.get("username") or "").strip()
        if not self.ACCOUNT_NAME_RE.fullmatch(username):
            self.send_json({"error": "invalid account name"}, 400)
            return
        sp, st = self.running_world(body.get("instance") or "")
        if not sp or st["state"] != "running":
            self.send_json({"error": "that worldserver is not running"}, 409)
            return
        masks = mask_values(load_secrets(), load_raw_config())
        ok, output, err = self.run_console(sp, f"account info {username}", masks)
        self.send_json({"ok": ok, "output": output, "error": err})

    def api_console_get(self, query):
        """Scrollback for a server's console."""
        instance = query.get("instance", [""])[0]
        sp, st = self.running_world(instance)
        if not sp:
            self.send_json({"error": "unknown installation"}, 404)
            return
        console = Path(sp["console"])
        self.scrub_console(console)
        try:
            start = int(query.get("from", ["0"])[0])
        except ValueError:
            start = 0
        size = console.stat().st_size if console.is_file() else 0
        if start and start <= size:
            try:
                with open(console, "r", errors="replace") as fh:
                    fh.seek(start)
                    text = fh.read()
            except OSError:
                text = ""
            lines = [services.ANSI_RE.sub("", l).rstrip() for l in text.splitlines() if l.strip()]
        else:
            lines = services.tail(console, lines=400)
        masks = mask_values(load_secrets(), load_raw_config())
        self.send_json({
            "instance": instance, "state": st["state"], "size": size,
            "running": st["state"] == "running",
            "console": str(console),
            "lines": [redact(self.mask_secret_line(l), masks) for l in lines],
        })

    def api_console_send(self):
        body = self.read_json()
        instance = body.get("instance") or ""
        command = (body.get("command") or "").strip()
        if not command:
            self.send_json({"error": "no command"}, 400)
            return
        if "\n" in command or "\r" in command:
            self.send_json({"error": "one command at a time"}, 400)
            return
        sp, st = self.running_world(instance)
        if not sp:
            self.send_json({"error": "unknown installation"}, 404)
            return
        if st["state"] != "running":
            self.send_json({"error": f"{instance}'s worldserver is not running"}, 409)
            return
        masks = mask_values(load_secrets(), load_raw_config())
        ok, output, err = self.run_console(sp, command, masks)
        if not ok:
            self.send_json({"error": err}, 500)
            return
        console = Path(sp["console"])
        self.send_json({"ok": True, "command": self.mask_secret_line(command),
                        "output": output,
                        "size": console.stat().st_size if console.is_file() else 0})

    def api_service_action(self, key, action):
        sp = find_service(key)
        if not sp:
            self.send_json({"error": "no such service"}, 404)
            return
        with SERVICE_LOCK:
            handle = SERVICE_HANDLES.get(key)
            messages = []
            ok = True
            if action == "start":
                ok, msg, proc = services.start(sp)
                messages.append(msg)
                if proc is not None:
                    SERVICE_HANDLES[key] = proc
            elif action == "stop":
                ok, msg = services.stop(sp, handle)
                messages.append(msg)
                SERVICE_HANDLES.pop(key, None)
            else:
                def adopt(proc, _key=key):
                    if proc is not None:
                        SERVICE_HANDLES[_key] = proc
                    else:
                        SERVICE_HANDLES.pop(_key, None)
                ok, msg = services.restart(sp, handle, on_started=adopt)
                messages.append(msg)
                SERVICE_HANDLES.pop(key, None)
            status = services.status(sp, SERVICE_HANDLES.get(key),
                                     read_conf=realms.read_conf,
                                     managed_pids={s["pid"] for s
                                                   in service_status_all() if s["pid"]})
        self.send_json({"ok": ok, "messages": messages, "service": status},
                       200 if ok else 409)

    def module_target(self, body):
        """Resolve (instance, module dir) for a delete request, or None.

        The name is checked as a bare directory name and the resolved path is
        required to sit exactly one level under the install's modules/ - so a
        crafted name cannot walk out of the tree.
        """
        try:
            cfg = load_config()
        except ConfigError:
            return None, None, "config error"
        inst = cfg["instances"].get(body.get("instance") or "")
        if not inst:
            return None, None, "unknown installation"
        name = (body.get("name") or "").strip()
        if not name or "/" in name or "\\" in name or name.startswith("."):
            return None, None, "not a module directory name"
        modules = (Path(inst["source"]) / "modules").resolve()
        target = (modules / name).resolve()
        if target.parent != modules or target == modules:
            return None, None, "that path is not inside this install's modules/"
        if not target.is_dir():
            return None, None, f"{target} is not a directory"
        return inst, target, ""

    def module_state(self, inst, target):
        """Everything worth knowing before deleting it."""
        name = target.name
        info = {"instance": inst["id"], "name": name, "path": str(target)}

        files = 0
        size = 0
        for root, dirs, names in os.walk(target):
            for f in names:
                files += 1
                try:
                    size += (Path(root) / f).lstat().st_size
                except OSError:
                    pass
        info["files"] = files
        info["bytes"] = size

        info["is_repo"] = (target / ".git").exists()
        if info["is_repo"]:
            rc, dirty, _ = capture(["git", "status", "--porcelain"], cwd=target)
            lines = [l for l in (dirty or "").splitlines() if l.strip()]
            info["modified"] = [l for l in lines if not l.startswith("??")]
            info["untracked"] = [l[3:] for l in lines if l.startswith("??")]
            rc, url, _ = capture(["git", "remote", "get-url", "origin"], cwd=target)
            info["remote"] = url
            rc, branch, _ = capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=target)
            info["branch"] = branch
            rc, ahead, _ = capture(
                ["git", "log", "--oneline", "@{upstream}..HEAD"], cwd=target)
            if rc == 0:
                info["unpushed"] = [l for l in (ahead or "").splitlines() if l.strip()]
                info["no_upstream"] = False
            else:
                # No tracking branch, so nothing here has been pushed anywhere:
                # every commit exists only in this directory. Reporting "0
                # unpushed" would be the most dangerous possible answer.
                info["no_upstream"] = True
                rc, allc, _ = capture(["git", "log", "--oneline", "-20"], cwd=target)
                info["unpushed"] = [l for l in (allc or "").splitlines() if l.strip()]
            rc, head, _ = capture(["git", "log", "-1", "--format=%h %cI %s"], cwd=target)
            info["head"] = head
        else:
            info["modified"], info["untracked"], info["unpushed"] = [], [], []
            info["no_upstream"] = False

        declared = [m for m in inst.get("modules", []) if m.get("name") == name]
        info["declared"] = bool(declared)
        info["declaration"] = declared[0] if declared else None
        # a declared module comes straight back on the next pull
        info["returns_on_pull"] = bool(declared)
        return info

    def api_module_preview(self):
        inst, target, err = self.module_target(self.read_json())
        if err:
            self.send_json({"error": err}, 400 if inst is None else 404)
            return
        self.send_json(self.module_state(inst, target))

    def api_module_delete(self):
        body = self.read_json()
        inst, target, err = self.module_target(body)
        if err:
            self.send_json({"error": err}, 400 if inst is None else 404)
            return
        state = self.module_state(inst, target)
        name = state["name"]

        if (body.get("confirm") or "").strip() != name:
            self.send_json({"error": "deleting a module removes it from disk and cannot "
                                     f"be undone, so it needs its name as confirmation. "
                                     f"Expected {name!r}.", "state": state}, 400)
            return

        at_risk = state["modified"] + state["untracked"] + state["unpushed"]
        if at_risk and not body.get("force"):
            self.send_json({
                "error": "this checkout holds work that exists nowhere else: "
                         f"{len(state['modified'])} modified, "
                         f"{len(state['untracked'])} untracked, "
                         f"{len(state['unpushed'])} unpushed commit(s)"
                         + (" (the branch tracks no remote, so none of its history "
                            "has been pushed anywhere)" if state.get("no_upstream") else "")
                         + ". Push or copy it out first, or re-send with force.",
                "state": state}, 409)
            return

        try:
            shutil.rmtree(target)
        except OSError as exc:
            self.send_json({"error": str(exc), "state": state}, 500)
            return

        removed_declaration = False
        if body.get("remove_declaration") and state["declared"]:
            raw = load_raw_config()
            for entry in raw.get("instances", []):
                if entry.get("id") != inst["id"]:
                    continue
                entry["modules"] = [m for m in entry.get("modules", [])
                                    if m.get("name") != name]
            errors = save_config_text(json.dumps(raw, indent=2))
            removed_declaration = not errors

        self.send_json({
            "ok": True, "deleted": str(target), "state": state,
            "removed_declaration": removed_declaration,
            "note": ("Still declared in the config, so the next pull clones it again."
                     if state["declared"] and not removed_declaration else
                     "Re-run Configure and rebuild to drop it from the server binary."),
        })

    def api_fetch(self, inst_id):
        """git fetch only - refresh 'behind origin' without touching the tree."""
        try:
            cfg = load_config()
        except ConfigError as exc:
            self.send_json({"error": str(exc)}, 500)
            return
        inst = cfg["instances"].get(inst_id)
        if not inst:
            self.send_json({"error": "unknown instance"}, 400)
            return
        results = []
        paths = [Path(inst["source"])] + [
            module_path(inst, m) for m in resolved_modules(inst)
        ]
        for p in paths:
            if not (p / ".git").exists():
                # not cloned yet, or a module copied in by hand - neither is a
                # fetch failure, so do not report it as one
                results.append({"path": str(p), "ok": True, "skipped": "not a checkout"})
                continue
            rc, out, err = capture(
                ["git", "fetch", "--prune", "--tags", "origin"], cwd=p, timeout=300
            )
            results.append({"path": str(p), "ok": rc == 0, "error": err if rc else ""})
        index = list(cfg["instances"]).index(inst_id)
        self.send_json({"results": results,
                        "instance": instance_state(inst, index)})


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default 127.0.0.1; use 0.0.0.0 only behind "
                         "a firewall, and set --token)")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--token", default=os.environ.get("ACBUILD_TOKEN", ""),
                    help="require ?token=... (recommended when not on localhost)")
    args = ap.parse_args()

    if os.geteuid() == 0:
        sys.exit("Refusing to run as root: builds would leave root-owned files "
                 "in the build and install trees.")
    try:
        cfg = load_config()
    except ConfigError as exc:
        sys.exit(f"config error: {exc}")

    global TOKEN
    TOKEN = args.token
    if args.host not in ("127.0.0.1", "localhost", "::1") and not TOKEN:
        print("WARNING: listening off-localhost without --token. Anyone who can "
              "reach this port can run builds and check out arbitrary refs.",
              file=sys.stderr)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    url = f"http://{args.host}:{args.port}/"
    if TOKEN:
        url += f"?token={TOKEN}"
    print(f"acbuild serving {len(cfg['instances'])} instances on {url}")
    for inst in cfg["instances"].values():
        print(f"  {inst['id']:<12} {inst['source']}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
        if MANAGER.running:
            print("a build is still running; it keeps going in the background")
        httpd.shutdown()


if __name__ == "__main__":
    main()
