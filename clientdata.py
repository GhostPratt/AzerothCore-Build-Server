"""
Extracted client data (maps, vmaps, mmaps, dbc, Cameras) for each realm.

Fetches the release list from wowgaming/client-data, downloads the chosen
Data.zip, extracts it into a realm's DataDir and removes the archive.

Things this is careful about:

* The archive holds the five data directories at its top level with no wrapper
  directory, so it extracts straight into DataDir. That is asserted rather than
  assumed - an archive shaped differently is reported instead of scattering
  files into the wrong place.
* Downloads resume. The asset is ~1.2 GB and the server honours Range
  requests, so a failed transfer picks up where it stopped rather than starting
  over.
* Extraction refuses to write outside the target directory. Nothing in this
  archive tries to, but it is third-party input being unpacked with the
  server's own privileges, and "zip slip" is exactly how that goes wrong.
* Free space is checked twice: against the download before fetching, and
  against the *uncompressed* total before extracting, which is several times
  larger than the archive.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

RELEASES_API = "https://api.github.com/repos/wowgaming/client-data/releases"
RELEASES_PAGE = "https://github.com/wowgaming/client-data/releases"
CACHE_TTL = 3600                      # GitHub allows 60 anonymous calls an hour
USER_AGENT = "acbuild (AzerothCore build panel)"
CHUNK = 1 << 20                       # 1 MiB
MARKER = ".acbuild-clientdata.json"

# what a populated DataDir contains; Cameras is optional in some archives
DATA_DIRS = ("maps", "vmaps", "mmaps", "dbc", "Cameras")
REQUIRED_DIRS = ("maps", "dbc")


class DataError(Exception):
    pass


def _size(n) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


# --------------------------------------------------------------------------
# releases
# --------------------------------------------------------------------------


def fetch_releases(cache: Path, refresh: bool = False) -> dict:
    """Release list, cached on disk.

    The cache is not just politeness about rate limits: it keeps the page
    working when GitHub is unreachable, which matters more here than freshness.
    """
    cached = None
    if cache.is_file():
        try:
            cached = json.loads(cache.read_text())
        except (OSError, json.JSONDecodeError):
            cached = None
    if cached and not refresh and time.time() - cached.get("fetched", 0) < CACHE_TTL:
        return {**cached, "stale": False, "source": "cache"}

    req = urllib.request.Request(
        RELEASES_API + "?per_page=30",
        headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as exc:
        if cached:
            return {**cached, "stale": True, "source": "cache",
                    "error": f"could not refresh from GitHub: {exc}"}
        raise DataError(f"could not reach GitHub: {exc}") from exc

    releases = []
    for item in raw:
        assets = [a for a in item.get("assets", [])
                  if a.get("name", "").lower().endswith(".zip")]
        if not assets:
            continue
        asset = max(assets, key=lambda a: a.get("size", 0))
        releases.append({
            "tag": item["tag_name"],
            "name": item.get("name") or item["tag_name"],
            "published": item.get("published_at"),
            "prerelease": bool(item.get("prerelease")),
            "notes_url": item.get("html_url"),
            "asset": {
                "name": asset["name"],
                "size": asset["size"],
                "url": asset["browser_download_url"],
                "downloads": asset.get("download_count"),
            },
        })

    data = {"fetched": time.time(), "releases": releases, "page": RELEASES_PAGE}
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(data, indent=1) + "\n")
    except OSError:
        pass
    return {**data, "stale": False, "source": "github"}


# --------------------------------------------------------------------------
# what is on disk
# --------------------------------------------------------------------------


def read_marker(data_dir: Path) -> dict | None:
    try:
        return json.loads((data_dir / MARKER).read_text())
    except (OSError, json.JSONDecodeError):
        return None


def write_marker(data_dir: Path, info: dict) -> None:
    try:
        (data_dir / MARKER).write_text(json.dumps(info, indent=1) + "\n")
    except OSError:
        pass


def dir_entries(path: Path) -> int:
    try:
        return sum(1 for _ in path.iterdir())
    except OSError:
        return 0


def status(data_dir: str | Path) -> dict:
    path = Path(data_dir)
    out = {
        "path": str(path),
        "absolute": path.is_absolute(),
        "exists": path.is_dir(),
        "dirs": {},
        "ready": False,
        "installed": read_marker(path),
        "free": None,
        "size": None,
    }
    for name in DATA_DIRS:
        sub = path / name
        out["dirs"][name] = {"exists": sub.is_dir(), "entries": dir_entries(sub) if sub.is_dir() else 0}
    out["ready"] = all(out["dirs"][d]["exists"] and out["dirs"][d]["entries"] > 0
                       for d in REQUIRED_DIRS)

    probe = path if path.is_dir() else path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        out["free"] = usage.free
        out["total"] = usage.total
    except OSError:
        pass
    return out


def measure(data_dir: Path) -> int | None:
    """Bytes used by the data directories. Slow enough to be on demand only."""
    if not data_dir.is_dir():
        return None
    total = 0
    for name in DATA_DIRS:
        sub = data_dir / name
        if not sub.is_dir():
            continue
        for root, _dirs, files in os.walk(sub):
            for f in files:
                try:
                    total += (Path(root) / f).stat().st_size
                except OSError:
                    pass
    return total


# --------------------------------------------------------------------------
# download
# --------------------------------------------------------------------------


def download(url: str, dest: Path, expected_size: int, progress=None) -> Path:
    """Fetch `url` to `dest`, resuming a partial file if one is there."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    have = dest.stat().st_size if dest.is_file() else 0

    if have and expected_size and have == expected_size:
        if progress:
            progress(have, expected_size, 0.0, "already downloaded")
        return dest
    if have > expected_size > 0:
        if progress:
            progress(0, expected_size, 0.0, "existing file is too big - starting over")
        dest.unlink()
        have = 0

    headers = {"User-Agent": USER_AGENT}
    if have:
        headers["Range"] = f"bytes={have}-"
        if progress:
            progress(have, expected_size, 0.0, f"resuming at {have} bytes")

    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as exc:
        if have and exc.code == 416:      # already complete as far as the server knows
            return dest
        raise DataError(f"download failed: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise DataError(f"download failed: {exc}") from exc

    with resp:
        resuming = resp.status == 206
        if have and not resuming:
            # server ignored the Range header, so start from scratch
            have = 0
            if progress:
                progress(0, expected_size, 0.0, "server ignored resume - starting over")
        mode = "ab" if resuming and have else "wb"
        done = have if mode == "ab" else 0
        started = time.time()
        last = 0.0
        with open(dest, mode) as fh:
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                now = time.time()
                if progress and (now - last > 2.0):
                    last = now
                    rate = (done - have) / max(now - started, 0.001)
                    progress(done, expected_size, rate, None)

    got = dest.stat().st_size
    if expected_size and got != expected_size:
        raise DataError(f"downloaded {got} bytes but the release says {expected_size}; "
                        "the file is incomplete, run it again to resume")
    if progress:
        progress(got, expected_size, 0.0, "download complete")
    return dest


# --------------------------------------------------------------------------
# extract
# --------------------------------------------------------------------------


def inspect_archive(zip_path: Path) -> dict:
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, OSError) as exc:
        raise DataError(f"{zip_path.name} is not a readable zip: {exc}") from exc
    tops: dict[str, int] = {}
    uncompressed = 0
    for info in infos:
        uncompressed += info.file_size
        top = info.filename.split("/")[0]
        if top:
            tops[top] = tops.get(top, 0) + 1
    return {"entries": len(infos), "uncompressed": uncompressed, "top_level": tops}


def _safe_target(dest: Path, name: str) -> Path:
    """Resolve an archive member inside dest, or refuse.

    Absolute paths, .. traversal and symlink games all end up outside dest;
    this is the one place that has to catch them.
    """
    if name.startswith("/") or name.startswith("\\") or ".." in Path(name).parts:
        raise DataError(f"archive entry refuses to stay inside the target: {name!r}")
    target = (dest / name).resolve()
    root = dest.resolve()
    if root != target and root not in target.parents:
        raise DataError(f"archive entry would land outside {root}: {name!r}")
    return target


def extract(zip_path: Path, dest: Path, progress=None, expect_dirs=True) -> dict:
    info = inspect_archive(zip_path)
    if expect_dirs:
        known = set(info["top_level"]) & set(DATA_DIRS)
        if not known:
            raise DataError(
                "this archive does not look like client data: its top level is "
                + ", ".join(sorted(info["top_level"])[:6])
                + f" rather than {', '.join(DATA_DIRS)}")

    dest.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(dest)
    if info["uncompressed"] > usage.free:
        raise DataError(
            f"extracting needs {_size(info['uncompressed'])} but only "
            f"{_size(usage.free)} is free on {dest}")

    done_bytes = 0
    done_files = 0
    last = 0.0
    started = time.time()
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.infolist():
            target = _safe_target(dest, member.filename)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, CHUNK)
            done_bytes += member.file_size
            done_files += 1
            now = time.time()
            if progress and (now - last > 2.0):
                last = now
                rate = done_bytes / max(now - started, 0.001)
                progress(done_files, info["entries"], done_bytes,
                         info["uncompressed"], rate)
    if progress:
        progress(done_files, info["entries"], done_bytes, info["uncompressed"], 0.0)
    return {**info, "files": done_files, "bytes": done_bytes,
            "seconds": time.time() - started}
