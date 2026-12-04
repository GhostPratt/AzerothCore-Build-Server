"""
Process control for the AzerothCore servers acbuild manages.

Only the authserver is wired up so far, but nothing here is auth-specific -
adding the worldservers is a matter of building more specs.

Design notes worth knowing:

* Servers are started with ``start_new_session=True`` and their console output
  redirected to a file, so a started server survives acbuild being restarted.
  Status therefore cannot rely on holding a handle: it is derived from a state
  file plus /proc, and the process handle is only an optimisation that gets us
  an exit code while we still have it.
* Liveness checks the pid *and* that /proc/<pid>/cmdline still refers to the
  same binary. A bare "does this pid exist" check reports someone else's
  process as your server after a pid wrap.
* AzerothCore's own ``PidFile`` is not trusted as the source of truth: it is
  empty in a stock config and only written once realm config has been applied.
  acbuild keeps its own state file and reads PidFile only to cross-check.
"""

from __future__ import annotations

import json
import os
import re
import signal
import shutil
import subprocess
import threading
import time
from pathlib import Path

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

MAX_CONSOLE_BYTES = 5 * 1024 * 1024      # rotate the console log past this
START_SETTLE_SECONDS = 2.0               # long enough to catch an instant exit

SERVER_KINDS = {
    "auth": {
        "binary": "authserver",
        "conf": "authserver.conf",
        "label": "authserver",
        "port_key": "RealmServerPort",
        "default_port": 3724,
        # SIGTERM closes its listeners and drops the db pool; quick.
        "stop_grace": 15.0,
        "needs_stdin": False,
    },
    "world": {
        "binary": "worldserver",
        "conf": "worldserver.conf",
        "label": "worldserver",
        "port_key": "WorldServerPort",
        "default_port": 8085,
        # SIGTERM runs the real shutdown path: every online player is saved and
        # the character database is flushed. Killing that half way loses player
        # data, so it gets minutes rather than seconds.
        "stop_grace": 300.0,
        # The CLI thread treats stdin EOF as "shut down" (CliRunnable.cpp), so a
        # worldserver started with stdin on /dev/null stops itself seconds after
        # boot - with exit code 0, indistinguishable from a clean shutdown.
        "needs_stdin": True,
    },
}


def spec(inst: dict, kind: str, run_dir: Path, port: int | None = None,
         grace: float | None = None) -> dict:
    meta = SERVER_KINDS[kind]
    install = Path(inst["install"])
    return {
        "grace": float(grace) if grace else meta["stop_grace"],
        # run under gdb so a crash leaves a backtrace instead of nothing
        "gdb": bool(inst.get("gdb")),
        "crashes": install / "logs" / "crashes",
        "needs_stdin": meta["needs_stdin"],
        "stdin_fifo": run_dir / f"{inst['id']}-{kind}.stdin",
        "key": f"{inst['id']}-{kind}",
        "instance": inst["id"],
        "label": inst.get("label", inst["id"]),
        "kind": kind,
        "name": meta["label"],
        "binary": install / "bin" / meta["binary"],
        "conf": install / "etc" / meta["conf"],
        "cwd": install / "bin",
        "logs": install / "logs",
        "console": install / "logs" / f"{meta['binary']}.console.log",
        "state": run_dir / f"{inst['id']}-{kind}.json",
        "port": port or meta["default_port"],
    }


# --------------------------------------------------------------------------
# /proc helpers - no external tools, nothing to install
# --------------------------------------------------------------------------


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [p for p in raw.decode("utf-8", "replace").split("\0") if p]


def _matches_binary(argv: list[str], binary: Path) -> bool:
    """Does this command line belong to the given server binary?

    Checks every argument, not just argv[0]: a binary invoked through an
    interpreter or a wrapper script has the real path in argv[1], and treating
    that as "not our process" reports a perfectly healthy server as dead.
    """
    target = str(binary)
    for part in argv:
        if part == target:
            return True
        if part.startswith("/") and Path(part).name == binary.name:
            return True
    return False


def _alive(pid: int, binary: Path, expect_start: float | None = None) -> bool:
    """Alive *and* still the process we started.

    expect_start guards against pid reuse: a recycled pid running the same
    binary would otherwise pass, and we would report someone else's server as
    ours.
    """
    argv = _cmdline(pid)
    if not argv or not _matches_binary(argv, binary):
        return False
    if expect_start:
        actual = _proc_start_time(pid)
        if actual and abs(actual - expect_start) > 30:
            return False
    return True


def _proc_start_time(pid: int) -> float | None:
    """Boot-relative start time turned into a wall clock timestamp."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        # field 22, after the (possibly space-containing) comm field
        after = stat.rsplit(")", 1)[1].split()
        ticks = float(after[19])
        btime = None
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                btime = float(line.split()[1])
                break
        if btime is None:
            return None
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return None


def _rss_bytes(pid: int) -> int | None:
    try:
        fields = Path(f"/proc/{pid}/statm").read_text().split()
        return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, IndexError, ValueError):
        return None


def _listening(port: int) -> bool:
    """True if anything holds a LISTEN socket on this TCP port."""
    want = f"{port:04X}"
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 4:
                continue
            local, state = parts[1], parts[3]
            if state == "0A" and local.rsplit(":", 1)[-1].upper() == want:
                return True
    return False


def proc_table() -> list[tuple[int, list[str]]]:
    """One pass over /proc: every pid with its command line.

    A status request for several services used to walk /proc once or twice per
    service. Each walk is a few thousand tiny reads, and in a threaded server
    every one of them hands the interpreter lock to whichever thread wants it,
    so overlapping requests slowed each other down by orders of magnitude.
    Taking the table once and passing it down keeps that to a single walk.
    """
    table = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return table
    for name in entries:
        if not name.isdigit():
            continue
        argv = _cmdline(int(name))
        if argv:
            table.append((int(name), argv))
    return table


def find_by_spec(sp: dict, procs=None) -> int | None:
    """A running process that is unmistakably this install's server.

    Each install is started with `-c <its own etc/…conf>`, and no two installs
    share that path, so a process carrying it is that server - whoever started
    it. Without this, a server started outside the panel looks stopped *and*
    gets reported as a stray on every card, because the only thing tying a
    process to an install was the pid acbuild happened to record.
    """
    conf = str(sp["conf"])
    for pid, argv in (proc_table() if procs is None else procs):
        if conf in argv and _matches_binary(argv, sp["binary"]):
            return pid
    return None


def find_stray(binary_name: str, exclude_pids=(), procs=None) -> list[dict]:
    """Processes running this server binary that acbuild does not account for.

    Exactly one authserver may run against a given auth database, so a second
    one - started by hand, or left over from a crash - is worth surfacing. Every
    pid the panel knows about is excluded, so one realm's worldserver is never
    reported as a stray on another realm's card.
    """
    exclude = {int(p) for p in exclude_pids if p}
    found = []
    for pid, argv in (proc_table() if procs is None else procs):
        if pid in exclude:
            continue
        # argv[0], or an absolute path argument that names the binary. The
        # absolute-path requirement keeps `grep authserver` out of the results.
        hit = Path(argv[0]).name == binary_name or any(
            a.startswith("/") and Path(a).name == binary_name for a in argv[1:])
        if not hit:
            continue
        found.append({"pid": pid, "cmdline": " ".join(argv)[:300]})
    return found


def tail(path: Path, lines: int = 25, max_bytes: int = 200_000) -> list[str]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            data = fh.read()
    except OSError:
        return []
    text = ANSI_RE.sub("", data.decode("utf-8", "replace"))
    return [l for l in text.splitlines()[-lines:]]


def server_log(sp: dict, read_conf) -> Path | None:
    """Where the server writes its *own* log.

    This matters more than the console capture: AzerothCore sends the
    interesting failures (a refused database, a bad config value) through its
    logger to the Auth.log/Server.log appender, and only the banner to stdout.
    With LogsDir empty - the stock value - that file lands in the working
    directory rather than logs/, which is why it gets resolved here rather than
    assumed.
    """
    if not sp["conf"].is_file():
        return None
    appender = "Appender.Auth" if sp["kind"] == "auth" else "Appender.Server"
    values = read_conf(sp["conf"], ["LogsDir", appender])
    spec_line = values.get(appender, "")
    # Appender.Auth=2,5,0,Auth.log,w  ->  the 4th field is the file name
    parts = [p.strip() for p in spec_line.split(",")]
    filename = parts[3] if len(parts) > 3 and parts[3] else None
    if not filename:
        filename = "Auth.log" if sp["kind"] == "auth" else "Server.log"
    logs_dir = (values.get("LogsDir") or "").strip()
    base = Path(logs_dir) if logs_dir else sp["cwd"]
    return base / filename


# --------------------------------------------------------------------------
# state file
# --------------------------------------------------------------------------


def read_state(sp: dict) -> dict:
    try:
        return json.loads(sp["state"].read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def write_state(sp: dict, data: dict) -> None:
    sp["state"].parent.mkdir(parents=True, exist_ok=True)
    sp["state"].write_text(json.dumps(data, indent=1) + "\n")


def clear_state(sp: dict) -> None:
    try:
        sp["state"].unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------
# status / start / stop
# --------------------------------------------------------------------------


def status(sp: dict, handle: subprocess.Popen | None = None, read_conf=None,
           managed_pids=(), procs=None) -> dict:
    """Everything the UI needs, derived from disk and /proc.

    Never raises: a status endpoint that can 500 is worse than one that says
    "unknown".
    """
    out = {
        "key": sp["key"],
        "instance": sp["instance"],
        "label": sp["label"],
        "kind": sp["kind"],
        "name": sp["name"],
        "binary": str(sp["binary"]),
        "conf": str(sp["conf"]),
        "console": str(sp["console"]),
        "port": sp["port"],
        "installed": sp["binary"].is_file(),
        "configured": sp["conf"].is_file(),
        "state": "stopped",
        "pid": None,
        "started": None,
        "uptime": None,
        "rss": None,
        "listening": _listening(sp["port"]),
        "exit_code": None,
        "log": tail(sp["console"]),
    }

    if read_conf is not None:
        slog = server_log(sp, read_conf)
        if slog is not None:
            out["server_log"] = str(slog)
            out["server_log_exists"] = slog.is_file()
            out["server_log_tail"] = tail(slog, lines=20)

    saved = read_state(sp)
    pid = saved.get("pid")
    action = saved.get("action")
    out["message"] = saved.get("message")
    out["grace"] = sp["grace"]

    # an exit code is only available while we still hold the handle
    if handle is not None and handle.poll() is not None:
        out["exit_code"] = handle.returncode

    adopted = None
    if not (pid and _alive(int(pid), sp["binary"], saved.get("started"))):
        # not the process we recorded - is this install's server running anyway?
        adopted = find_by_spec(sp, procs)

    if adopted is not None:
        started = _proc_start_time(adopted)
        out.update(state="running", pid=adopted, adopted=True, started=started,
                   uptime=(time.time() - started) if started else None,
                   rss=_rss_bytes(adopted))
    elif pid and _alive(int(pid), sp["binary"], saved.get("started")):
        started = saved.get("started") or _proc_start_time(int(pid))
        out.update(state="stopping" if action == "stopping" else "running",
                   pid=int(pid),
                   started=started,
                   uptime=(time.time() - started) if started else None,
                   rss=_rss_bytes(int(pid)))
        if action == "stopping":
            began = saved.get("action_started")
            out["stopping_for"] = (time.time() - began) if began else None
    elif action == "restarting":
        # between the shutdown finishing and the new process appearing
        out["state"] = "restarting"
    elif pid and action == "stopping":
        # it went away because we asked it to; the watchdog is about to clear
        # the state file, and flashing "exited" in that window reads as a crash
        out["state"] = "stopped"
        out["pid"] = None
    elif pid:
        # we started something and it is gone: that is an exit, not a clean stop
        out["state"] = "exited"
        out["pid"] = None
        out["exited_at"] = saved.get("exited_at")
        if out["exit_code"] is None:
            out["exit_code"] = saved.get("exit_code")

    out["strays"] = find_stray(sp["binary"].name,
                               exclude_pids=set(managed_pids) | {out["pid"]},
                               procs=procs)
    return out


def _open_stdin(sp: dict) -> int | None:
    """A stdin the server will never see EOF on.

    A FIFO opened O_RDWR has a writer for as long as it is open - itself - so
    reads block instead of returning EOF. That keeps the worldserver's CLI
    thread parked rather than shutting the server down, and it survives acbuild
    restarting because the fd belongs to the child. Commands can still be
    delivered later by writing a line into the same FIFO.
    """
    if not sp["needs_stdin"]:
        return None
    path = sp["stdin_fifo"]
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and not path.is_fifo():
            path.unlink()
        if not path.exists():
            os.mkfifo(path, 0o600)
        return os.open(path, os.O_RDWR)
    except OSError:
        return None


def send_command(sp: dict, command: str) -> tuple[bool, str]:
    """Write one line into a running server's console FIFO."""
    path = sp["stdin_fifo"]
    if not sp["needs_stdin"] or not path.is_fifo():
        return False, "this server has no console"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as exc:
        return False, f"console not open: {exc}"
    try:
        os.write(fd, (command.rstrip("\n") + "\n").encode())
        return True, "sent"
    except OSError as exc:
        return False, str(exc)
    finally:
        os.close(fd)


def _gdb_argv(sp: dict) -> tuple[list[str], Path | None]:
    """Wrap the server in gdb so a crash writes a backtrace.

    The mechanism AzerothCore's own startup-scripts use: gdb runs the binary in
    batch mode, and the commands after `run` only execute once the program
    stops - which in batch mode means it died on a signal.

    `--args` is deliberate: it puts the binary and `-c <conf>` into gdb's own
    argv, so every part of acbuild that recognises a server by its command line
    keeps working unchanged.
    """
    plain = [str(sp["binary"]), "-c", str(sp["conf"])]
    if not sp.get("gdb") or not shutil.which("gdb"):
        return plain, None

    crashes = Path(sp["crashes"])
    crashes.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d-%H-%M-%S")
    script = crashes / f"gdb-{stamp}.conf"
    report = crashes / f"gdb-{stamp}.txt"
    script.write_text(
        f"set logging file {report}\n"
        "set logging enabled on\n"
        "set debug timestamp\n"
        "set pagination off\n"
        "set confirm off\n"
        # the server is stopped by signalling it, so gdb has to pass those
        # through rather than stopping on them, or the shutdown that saves
        # every online player never runs
        "handle SIGTERM nostop noprint pass\n"
        "handle SIGINT  nostop noprint pass\n"
        "handle SIGPIPE nostop noprint pass\n"
        "run\n"
        "bt\n"
        "bt full\n"
        "info threads\n"
        "thread apply all backtrace full\n"
    )
    return (["gdb", "-x", str(script), "--batch", "--args"] + plain, report)


def _child_of(pid: int, comm: str) -> int | None:
    """The pid of `pid`'s child named `comm`, if it has one."""
    try:
        for task in (Path("/proc") / str(pid) / "task").iterdir():
            children = task / "children"
            if not children.is_file():
                continue
            for child in children.read_text().split():
                try:
                    name = (Path("/proc") / child / "comm").read_text().strip()
                except OSError:
                    continue
                if name == comm:
                    return int(child)
    except OSError:
        return None
    return None


def owned_pids(sp: dict, pid: int) -> set:
    """Every pid that belongs to one running service.

    Normally just the one. Under gdb the panel tracks gdb, and the server
    itself is its child - which still has the binary and `-c <conf>` on its
    command line, so leaving it out makes the panel report the very process it
    started as a stray belonging to nobody.
    """
    pids = {int(pid)}
    target = signal_target(sp, int(pid))
    if target != int(pid):
        pids.add(int(target))
    return pids


def signal_target(sp: dict, pid: int) -> int:
    """Which pid to signal to stop this service.

    Normally the process itself. Under gdb it is the server underneath: gdb in
    batch mode takes a SIGTERM as "stop debugging" and kills the inferior
    outright, which would lose the shutdown that saves every online player.
    """
    try:
        if (Path("/proc") / str(pid) / "comm").read_text().strip() != "gdb":
            return pid
    except OSError:
        return pid
    return _child_of(pid, Path(sp["binary"]).name) or pid


def _allow_core_dumps() -> None:
    """Ask the kernel for a core file if this process dies on a signal.

    A worldserver that segfaults leaves nothing behind by default: the soft
    RLIMIT_CORE is 0, so no core is written and there is no backtrace to read
    afterwards. The binary is built RelWithDebInfo and is not stripped, so a
    core plus gdb gives a usable stack - but only if one is produced.

    Runs in the child between fork and exec. Raising the soft limit to the
    hard limit needs no privileges; where the core lands is kernel.core_pattern,
    which does.
    """
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
        if soft != hard:
            resource.setrlimit(resource.RLIMIT_CORE, (hard, hard))
    except Exception:
        pass          # never let this stop a server from starting


def start(sp: dict) -> tuple[bool, str, subprocess.Popen | None]:
    """Launch detached. Returns (ok, message, handle)."""
    if not sp["binary"].is_file():
        return False, f"{sp['binary']} is not installed - run the install step first", None
    if not os.access(sp["binary"], os.X_OK):
        return False, f"{sp['binary']} is not executable", None
    if not sp["conf"].is_file():
        return False, (f"{sp['conf']} does not exist. The install step creates it from "
                       "the shipped .conf.dist."), None

    current = status(sp)
    if current["state"] == "running":
        return False, f"already running as pid {current['pid']}", None

    sp["logs"].mkdir(parents=True, exist_ok=True)
    console = sp["console"]
    if console.is_file() and console.stat().st_size > MAX_CONSOLE_BYTES:
        console.replace(console.with_suffix(console.suffix + ".1"))

    argv, crash_report = _gdb_argv(sp)
    try:
        fh = open(console, "a", buffering=1)
    except OSError as exc:
        return False, f"cannot write {console}: {exc}", None

    stdin_fd = _open_stdin(sp)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    fh.write(f"\n===== acbuild starting {sp['name']} at {stamp} =====\n")
    if crash_report:
        fh.write(f"===== under gdb; a crash backtrace goes to {crash_report} =====\n")
    fh.flush()
    try:
        proc = subprocess.Popen(
            argv, cwd=str(sp["cwd"]), stdout=fh, stderr=subprocess.STDOUT,
            stdin=stdin_fd if stdin_fd is not None else subprocess.DEVNULL,
            start_new_session=True, preexec_fn=_allow_core_dumps,
        )
    except OSError as exc:
        fh.close()
        return False, f"could not start: {exc}", None
    finally:
        if stdin_fd is not None:
            os.close(stdin_fd)      # the child keeps its own copy

    write_state(sp, {"pid": proc.pid, "started": time.time(), "argv": argv})

    # give it long enough to fall over, which is what a bad config or an
    # unreachable database does immediately
    deadline = time.time() + START_SETTLE_SECONDS
    while time.time() < deadline:
        if proc.poll() is not None:
            msg = (f"{sp['name']} started as pid {proc.pid} and exited immediately "
                   f"with code {proc.returncode}")
            write_state(sp, {"pid": proc.pid, "started": time.time(), "argv": argv,
                             "exit_code": proc.returncode, "exited_at": time.time(),
                             "message": msg})
            return False, msg, proc
        time.sleep(0.15)
    return True, f"{sp['name']} running as pid {proc.pid}", proc


def stop(sp: dict, handle: subprocess.Popen | None = None) -> tuple[bool, str]:
    """Ask the server to stop and return straight away.

    Stopping a worldserver means saving every online player, which can take
    minutes. Blocking an HTTP request on that is no good, so this signals and
    hands off to a watchdog thread; status() reports "stopping" until the
    process is actually gone.
    """
    current = status(sp, handle)
    pid = current["pid"]
    if current["state"] != "running" or not pid:
        clear_state(sp)
        return True, f"{sp['name']} was not running"

    # A process acbuild started is a session leader, so signalling the group
    # reaches its children. One started elsewhere shares a group with whatever
    # launched it - a shell, a terminal - so only the process itself is signalled.
    adopted = bool(current.get("adopted"))
    # Under gdb a signal is not enough: gdb is the tracer and swallows SIGTERM
    # (`handle ... pass` does not get it through reliably), so the server never
    # runs the shutdown that saves every online player. It has a console, and
    # its own shutdown command does the job properly - use that instead.
    target = signal_target(sp, pid)
    under_gdb = target != pid
    if under_gdb and sp.get("needs_stdin"):
        ok, _ = send_command(sp, "server shutdown 1")
        if ok:
            saved = read_state(sp)
            saved.update(action="stopping", action_started=time.time(), pid=pid,
                         adopted=adopted,
                         message=f"stopping {sp['name']} (pid {pid}) via its console")
            write_state(sp, saved)
            threading.Thread(target=_stop_watchdog, args=(sp, pid, adopted),
                             daemon=True).start()
            return True, (f"stopping {sp['name']} (pid {pid}) with 'server shutdown 1' "
                          f"- it is running under gdb, which does not pass signals on")

    try:
        if adopted or under_gdb:
            os.kill(target, signal.SIGTERM)
        else:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
    except ProcessLookupError:
        clear_state(sp)
        return True, "process had already gone"
    except PermissionError:
        return False, f"not allowed to signal pid {pid}"

    saved = read_state(sp)
    saved.update(action="stopping", action_started=time.time(), pid=pid,
                 adopted=adopted,
                 message=f"stopping {sp['name']} (pid {pid})")
    write_state(sp, saved)
    threading.Thread(target=_stop_watchdog, args=(sp, pid, adopted),
                     daemon=True).start()
    grace = int(sp["grace"])
    return True, (f"stopping {sp['name']} (pid {pid}); it has {grace}s to shut down "
                  "cleanly before being killed")


def _stop_watchdog(sp: dict, pid: int, adopted: bool = False) -> None:
    started = read_state(sp).get("started")
    deadline = time.time() + sp["grace"]
    while time.time() < deadline:
        if not _alive(pid, sp["binary"], started):
            clear_state(sp)
            return
        time.sleep(0.4)

    try:
        if adopted:
            os.kill(pid, signal.SIGKILL)
        else:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for _ in range(25):
        if not _alive(pid, sp["binary"], started):
            break
        time.sleep(0.2)
    write_state(sp, {"message": (f"{sp['name']} did not stop within "
                                 f"{int(sp['grace'])}s and was killed"),
                     "killed_at": time.time()})


def wait_stopped(sp: dict, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if status(sp)["state"] in ("stopped", "exited"):
            return True
        time.sleep(0.4)
    return False


def restart(sp: dict, handle: subprocess.Popen | None = None,
            on_started=None) -> tuple[bool, str]:
    """Stop, wait for the shutdown to finish, then start again - in the
    background, for the same reason stop() is."""
    ok, msg = stop(sp, handle)
    if not ok:
        return False, msg

    def worker():
        wait_stopped(sp, sp["grace"] + 30)
        write_state(sp, {"action": "restarting", "action_started": time.time(),
                         "message": f"restarting {sp['name']}"})
        ok2, msg2, proc = start(sp)
        saved = read_state(sp)
        saved["message"] = msg2
        write_state(sp, saved)
        if on_started:
            on_started(proc if ok2 else None)

    threading.Thread(target=worker, daemon=True).start()
    return True, f"restarting {sp['name']}"
