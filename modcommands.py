"""What chat commands an install's modules add, and who is allowed to use them.

Read straight out of the module sources, because nothing else knows. The
`command` table in the world database carries help text and a legacy security
column that the modern command system does not consult - the security level in
the C++ registration is what actually governs, so that is what this reads.

Two registration shapes are in use across the modules on this box:

    static ChatCommandTable t = { { "info", HandleInfo, SEC_PLAYER, Console::No } };
    ChatCommandBuilder village("village", fn, SEC_PLAYER, Console::No);

Nested tables are followed so a command comes out with its full path
(`playerbots account link`), and the security level comes from the leaf.
"""

from __future__ import annotations

import re
from pathlib import Path

# SEC_* levels as AzerothCore orders them
LEVELS = {
    "SEC_PLAYER": 0,
    "SEC_MODERATOR": 1,
    "SEC_GAMEMASTER": 2,
    "SEC_ADMINISTRATOR": 3,
    "SEC_CONSOLE": 4,
}
LEVEL_NAMES = {0: "player", 1: "moderator", 2: "gamemaster",
               3: "administrator", 4: "console"}

_TABLE = re.compile(r"ChatCommandTable\s+(\w+)\s*=\s*\{")
_ENTRY = re.compile(
    r'\{\s*"([^"]+)"\s*,\s*([A-Za-z_][\w:]*)\s*'
    r'(?:,\s*(SEC_[A-Z]+|rbac::[A-Z_]+)\s*,\s*((?:\w+::)*Console::\w+))?\s*\}')
_BUILDER = re.compile(
    r'ChatCommandBuilder\s+\w+\s*\(\s*"([^"]+)"\s*,\s*[^,]+,\s*'
    r'(SEC_[A-Z]+)\s*,\s*((?:\w+::)*Console::\w+)')


def _balanced(text: str, open_at: int) -> str:
    """The `{...}` block starting at open_at, braces balanced."""
    depth, i = 0, open_at
    while i < len(text):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_at:i + 1]
        i += 1
    return text[open_at:]


def _scan_file(path: Path) -> list[dict]:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    found = []

    # the builder form registers a single top-level command
    for m in _BUILDER.finditer(text):
        name, sec, console = m.groups()
        found.append({"command": name, "security": sec, "console": console,
                      "file": path.name})

    if "ChatCommandTable" in text:
        tables = {m.group(1): _balanced(text, m.end() - 1)
                  for m in _TABLE.finditer(text)}

        def walk(body: str, prefix: list[str], seen: set) -> None:
            for e in _ENTRY.finditer(body):
                name, handler, sec, console = e.groups()
                if sec is None:
                    if handler in tables and handler not in seen:
                        walk(tables[handler], prefix + [name], seen | {handler})
                    continue
                found.append({"command": " ".join(prefix + [name]),
                              "security": sec, "console": console or "",
                              "file": path.name})

        root = tables.get("commandTable")
        if root is None and tables:
            root = list(tables.values())[-1]
        if root is not None:
            walk(root, [], set())
    return found


def scan(modules_dir: Path) -> dict:
    """{module name: [command, ...]} for every module with a src/ directory."""
    out = {}
    if not modules_dir.is_dir():
        return out
    for mod in sorted(p for p in modules_dir.iterdir() if p.is_dir()):
        src = mod / "src"
        if not src.is_dir():
            continue
        commands = []
        for path in sorted(src.rglob("*.cpp")):
            commands.extend(_scan_file(path))
        # a command can be registered in more than one file; keep one of each
        unique = {}
        for c in commands:
            unique.setdefault((c["command"], c["security"]), c)
        if unique:
            out[mod.name] = sorted(unique.values(), key=lambda c: c["command"])
    return out


def player_commands(modules_dir: Path) -> dict:
    """Only what a plain player may run, by module."""
    out = {}
    for mod, commands in scan(modules_dir).items():
        allowed = [c for c in commands if c["security"] == "SEC_PLAYER"]
        if allowed:
            out[mod] = allowed
    return out


def summarise(modules_dir: Path) -> dict:
    """Everything the panel wants to show about one install's commands."""
    everything = scan(modules_dir)
    by_level = {}
    for commands in everything.values():
        for c in commands:
            level = LEVEL_NAMES.get(LEVELS.get(c["security"], 9), c["security"])
            by_level[level] = by_level.get(level, 0) + 1
    return {
        "modules": {m: [{**c,
                         "level": LEVEL_NAMES.get(LEVELS.get(c["security"], 9),
                                                  c["security"])}
                        for c in cmds]
                    for m, cmds in everything.items()},
        "player": {m: [c["command"] for c in cmds]
                   for m, cmds in player_commands(modules_dir).items()},
        "counts": by_level,
    }


def draft_motd(modules_dir: Path, realm_name: str = "") -> str:
    """A starting MOTD listing the player-accessible module commands.

    Deliberately plain - it is a draft to edit, not a finished notice. Lines are
    joined with '@', which is what the client splits on.
    """
    green = "|cff00ff00{}|r".format
    head = ("|cffffd000{}|r - commands the modules on this realm give you."
            .format(realm_name or "This realm"))
    lines = [head]
    for mod, commands in sorted(player_commands(modules_dir).items()):
        pretty = mod.removeprefix("mod-").replace("-", " ")
        listed = ", ".join(green("." + c["command"]) for c in commands)
        lines.append(f"{pretty}: {listed}")
    if len(lines) == 1:
        lines.append("No module commands are available to players on this realm.")
    return "@".join(lines)
