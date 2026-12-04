"""Exporting and importing the databases behind a realm.

The config export next door moves the *recipe* for a realm - which repo, which
modules, which ports. This moves the contents: the characters that have been
played, the world the server serves, whatever a module has accumulated. The two
are deliberately separate, because they travel at different times and have very
different sizes.

A bundle is one uncompressed tar holding a `manifest.json` and one gzipped SQL
dump per database:

    azbotstest-20260904-181500.acbuild-data.tar
      manifest.json
      characters.sql.gz
      world.sql.gz
      playerbots.sql.gz

Tar so it is one file to move and can be streamed a member at a time; the
members are already gzipped, so the tar itself is not compressed again.

**The dumps never name a database.** `mysqldump` is given a bare database name
rather than `--databases`, so the SQL carries no `CREATE DATABASE` or `USE`
line and can be restored into whatever the receiving realm calls its own
databases. That matters because acbuild names databases per install
(`acore_characters_azbotstest`), so a dump that pinned its source name could
only ever be restored onto the machine it came from.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

BUNDLE_FORMAT = 1
BUNDLE_SUFFIX = ".acbuild-data.tar"
MANIFEST_NAME = "manifest.json"
CHUNK = 1 << 20

# Restoring a few hundred megabytes of INSERTs is dominated by index
# maintenance and per-statement commits, so the session is relaxed for the
# duration. mysqldump's own output re-enables what it needs per table.
RESTORE_PREAMBLE = (
    b"SET SESSION FOREIGN_KEY_CHECKS = 0;\n"
    b"SET SESSION UNIQUE_CHECKS = 0;\n"
    b"SET SESSION SQL_MODE = 'NO_AUTO_VALUE_ON_ZERO';\n"
    b"SET autocommit = 0;\n"
)
RESTORE_EPILOGUE = b"\nCOMMIT;\n"


def cnf_value(value) -> str:
    """Quote a value for a MySQL option file.

    Unquoted values run to end of line and `#` starts a comment, so a password
    containing `#` is silently truncated and every connection fails with a
    misleading access-denied. Quote always, and escape what the quoting cannot
    carry.
    """
    text = str(value)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


@contextlib.contextmanager
def option_file(creds: dict):
    """A 0600 option file holding the credentials, removed on the way out.

    Credentials never go on the command line, where every user on the box
    could read them out of /proc.
    """
    tmp_dir = Path(tempfile.mkdtemp(prefix="acbuild-db-"))
    try:
        cnf = tmp_dir / "my.cnf"
        cnf.write_text(
            "[client]\n"
            f"host={cnf_value(creds['host'])}\n"
            f"port={int(creds['port'])}\n"
            f"user={cnf_value(creds['user'])}\n"
            f"password={cnf_value(creds['password'])}\n"
        )
        os.chmod(cnf, 0o600)
        yield cnf
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def tools_present() -> list[str]:
    """Which of the two clients we need are missing."""
    return [t for t in ("mysqldump", "mysql") if not shutil.which(t)]


def dump_component(database: str, creds: dict, dest: Path, *, on_start=None,
                   cancelled=None, on_progress=None, env=None) -> dict:
    """Dump one database into a gzip file, streaming through this process.

    Returns {"rc", "error", "sql_bytes", "gz_bytes", "sha256"}. The raw SQL is
    never written to disk - mysqldump's stdout is compressed as it arrives, so
    a 300 MB world database costs its compressed size and nothing more.
    """
    if shutil.which("mysqldump") is None:
        return {"rc": 127, "error": "mysqldump is not installed"}

    argv = [
        "mysqldump",
        "--single-transaction",      # consistent snapshot without locking
        "--quick",                   # stream rows instead of buffering
        "--routines", "--events", "--triggers",
        "--hex-blob",                # binary columns survive the round trip
        "--default-character-set=utf8mb4",
        "--no-tablespaces",          # avoids needing the PROCESS privilege
        database,                    # bare: no CREATE DATABASE, no USE
    ]
    digest = hashlib.sha256()
    sql_bytes = 0
    with option_file(creds) as cnf:
        argv.insert(1, f"--defaults-extra-file={cnf}")
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True, env=env)
        except OSError as exc:
            return {"rc": 127, "error": str(exc)}
        if on_start:
            on_start(proc)
        try:
            with gzip.open(dest, "wb", compresslevel=6) as gz:
                assert proc.stdout is not None
                while True:
                    if cancelled and cancelled():
                        proc.kill()
                        return {"rc": 130, "error": "cancelled"}
                    block = proc.stdout.read(CHUNK)
                    if not block:
                        break
                    gz.write(block)
                    digest.update(block)
                    sql_bytes += len(block)
                    if on_progress:
                        on_progress(sql_bytes)
        except OSError as exc:
            proc.kill()
            proc.wait()
            return {"rc": 1, "error": str(exc)}
        finally:
            if proc.stdout:
                proc.stdout.close()
        rc = proc.wait()
        err = (proc.stderr.read() or b"").decode(errors="replace").strip() if proc.stderr else ""
    if rc:
        return {"rc": rc, "error": err or f"mysqldump exited {rc}"}
    return {"rc": 0, "error": err, "sql_bytes": sql_bytes,
            "gz_bytes": dest.stat().st_size, "sha256": digest.hexdigest()}


def restore_component(database: str, creds: dict, source, *, on_start=None,
                      cancelled=None, on_progress=None, env=None,
                      expect_sha256: str = "") -> dict:
    """Feed one gzipped dump into `mysql <database>`.

    `source` is any readable binary stream - a file, or a member of a bundle
    read straight out of the tar, so a restore needs no scratch space either.
    """
    if shutil.which("mysql") is None:
        return {"rc": 127, "error": "the mysql client is not installed"}

    argv = ["mysql", "--default-character-set=utf8mb4", database]
    digest = hashlib.sha256()
    fed = 0
    with option_file(creds) as cnf:
        argv.insert(1, f"--defaults-extra-file={cnf}")
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True, env=env)
        except OSError as exc:
            return {"rc": 127, "error": str(exc)}
        if on_start:
            on_start(proc)
        assert proc.stdin is not None
        broken = False
        try:
            proc.stdin.write(RESTORE_PREAMBLE)
            with gzip.GzipFile(fileobj=source, mode="rb") as gz:
                while True:
                    if cancelled and cancelled():
                        proc.kill()
                        proc.wait()
                        return {"rc": 130, "error": "cancelled"}
                    block = gz.read(CHUNK)
                    if not block:
                        break
                    digest.update(block)
                    proc.stdin.write(block)
                    fed += len(block)
                    if on_progress:
                        on_progress(fed)
            proc.stdin.write(RESTORE_EPILOGUE)
        except BrokenPipeError:
            # mysql gave up early; its stderr says why, so let it be read below
            broken = True
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            proc.kill()
            proc.wait()
            return {"rc": 1, "error": f"reading the dump failed: {exc}"}
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        rc = proc.wait()
        err = (proc.stderr.read() or b"").decode(errors="replace").strip() if proc.stderr else ""
    if rc == 0 and expect_sha256 and not broken and digest.hexdigest() != expect_sha256:
        return {"rc": 1, "sql_bytes": fed,
                "error": "the dump did not match the checksum in the manifest - "
                         "it was applied, but the bundle may be damaged"}
    if rc:
        return {"rc": rc, "sql_bytes": fed, "error": err or f"mysql exited {rc}"}
    return {"rc": 0, "error": err, "sql_bytes": fed}


def file_sha256(path: Path) -> str:
    """Checksum of a file on disk, read in chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def verify_component(path: Path, arcname: str, expect: str) -> dict:
    """Hash one member of a bundle without decompressing or applying it.

    Cheap enough to run before a restore starts, which is the point: a damaged
    bundle should be refused while the database is still intact, rather than
    detected once its contents have already been fed to MySQL.
    """
    digest = hashlib.sha256()
    read = 0
    try:
        with tarfile.open(path, "r") as tar:
            handle = tar.extractfile(arcname)
            if handle is None:
                return {"ok": False, "error": f"{arcname} is not in the bundle"}
            while True:
                block = handle.read(CHUNK)
                if not block:
                    break
                digest.update(block)
                read += len(block)
    except (KeyError, tarfile.TarError, OSError) as exc:
        return {"ok": False, "error": f"cannot read {arcname}: {exc}"}
    got = digest.hexdigest()
    if expect and got != expect:
        return {"ok": False, "sha256": got, "bytes": read,
                "error": f"{arcname} does not match its checksum - the bundle is "
                         "damaged or was modified in transit"}
    return {"ok": True, "sha256": got, "bytes": read}


def write_bundle(dest: Path, manifest: dict, members: list[tuple[str, Path]]) -> None:
    """Pack the manifest and the dumps into one tar.

    The manifest goes in first so a reader can get at it without walking past
    a few hundred megabytes of dump.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    blob = (json.dumps(manifest, indent=2) + "\n").encode()
    with tarfile.open(dest, "w") as tar:
        info = tarfile.TarInfo(MANIFEST_NAME)
        info.size = len(blob)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(blob))
        for arcname, path in members:
            tar.add(path, arcname=arcname)


def read_manifest(path: Path) -> dict:
    """The manifest out of a bundle, or {"error": ...}."""
    try:
        with tarfile.open(path, "r") as tar:
            member = tar.getmember(MANIFEST_NAME)
            handle = tar.extractfile(member)
            if handle is None:
                return {"error": "the bundle has no readable manifest"}
            return json.loads(handle.read().decode())
    except KeyError:
        return {"error": f"not an acbuild data bundle - no {MANIFEST_NAME} inside"}
    except tarfile.TarError as exc:
        return {"error": f"cannot read the bundle: {exc}"}
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return {"error": f"the manifest is not valid JSON: {exc}"}
    except OSError as exc:
        return {"error": str(exc)}


@contextlib.contextmanager
def open_component(path: Path, arcname: str):
    """Read one dump out of a bundle without unpacking the rest."""
    with tarfile.open(path, "r") as tar:
        handle = tar.extractfile(arcname)
        if handle is None:
            raise KeyError(arcname)
        yield handle


def list_bundles(directory: Path) -> list[dict]:
    """Every bundle on disk, newest first, each with its manifest."""
    if not directory.is_dir():
        return []
    out = []
    for path in directory.iterdir():
        if not path.is_file() or not path.name.endswith(BUNDLE_SUFFIX):
            continue
        stat = path.stat()
        manifest = read_manifest(path)
        out.append({
            "name": path.name,
            "bytes": stat.st_size,
            "modified": int(stat.st_mtime),
            "manifest": None if manifest.get("error") else manifest,
            "error": manifest.get("error", ""),
        })
    out.sort(key=lambda b: b["modified"], reverse=True)
    return out
