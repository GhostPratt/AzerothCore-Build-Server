"""
Read an AzerothCore .conf file into something a form can be built from, and
write values back.

The files document themselves, so the UI is generated rather than hand written -
which is the only way to survive AzerothCore adding and removing options every
release. A block looks like this:

    #
    #    MaxPingTime
    #        Description: Time (in minutes) between database pings.
    #        Default:     30

    MaxPingTime = 30

so each option carries its own help text, default, and sometimes a Values
enumeration or a Range. One block can document several options at once (the
three *DatabaseInfo lines share one), and options appear under `# SECTION`
headers that give the form its grouping.

Writing back is deliberately conservative: only lines whose value actually
changed are touched, and the file's own spacing and quoting are preserved.
"""

from __future__ import annotations

import re
from pathlib import Path

RULE_RE = re.compile(r"^#{10,}\s*$")
# A boxed heading, as the playerbots module writes them:
#     ###################################
#     # GENERAL SETTINGS                #
#     ###################################
BOXED_RE = re.compile(r"^#\s+([A-Z0-9][A-Z0-9 &/'\-.()+]*?)\s+#\s*$")
# Free-form blocks put their metadata inline - "# Default: 0 (automatic)" -
# rather than in an indented Description:/Default: table. Only a known set of
# keys is recognised so that prose containing a colon stays prose.
LOOSE_META_RE = re.compile(
    r"^(Default|Note|NOTE|Example|Examples|Range|Values|Important|Format|Warning)"
    r"\s*:\s*(.*)$")
# A heading right after a rule line. The core shouts its section names, but
# modules title-case them, so case is not required - the rule line above is the
# signal. A colon or a trailing period means it is prose, not a heading.
SECTION_RE = re.compile(r"^#\s?([A-Z0-9][A-Za-z0-9 &/'\-()]{2,58})\s*$")
NAME_RE = re.compile(r"^#\s{2,6}([A-Za-z][A-Za-z0-9_.]*)\s*$")
META_RE = re.compile(r"^#\s{7,}([A-Z][A-Za-z ]*):\s?(.*)$")
CONT_RE = re.compile(r"^#\s{7,}(.*)$")
ASSIGN_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_.]*)(\s*)=(\s*)(.*?)[ \t]*$")
COMMENTED_ASSIGN_RE = re.compile(r"^#\s?([A-Za-z][A-Za-z0-9_.]*)\s*=")
INI_SECTION_RE = re.compile(r"^\[(\w+)\]\s*$")

BOOL_WORDS = ("enable", "disable", "true", "false", "yes", "no", "on", "off")
# A name ending in Enable/Enabled/Disable/Disabled, holding exactly 0 or 1 and
# documenting no alternatives, is how every module writes a switch - and some
# write nothing else at all, so there is no wording to go on.
SWITCH_NAME_RE = re.compile(r"(?:^|\.|_)(?:[Ee]nabled?|[Dd]isabled?)$")
# A "Values" list is only an exclusive choice when the description does not say
# to add them together. Getting this wrong would turn a bitmask into a dropdown
# that silently discards bits.
BITMASK_WORDS = ("combine", "bitmask", "bit mask", "mask", "flags", "sum of",
                 "add the values", "additive")


def _strip_quotes(value: str) -> tuple[str, bool]:
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1], True
    return value, False


def _enumerated(text: str) -> list[dict]:
    """Pull `0 - Something` lines out of a Values/Default block.

    The space after the dash is required, which is what separates a labelled
    value from a range. "0-12, 14-18 - Set a different stage" documents a range
    of eighteen possibilities, and reading it as a value called 0 turns a
    numeric field into a two-item dropdown that cannot express most of them.
    """
    out = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*(-?\d+)\s*[-–]\s+(.+?)\s*$", line)
        if m:
            label = m.group(2).strip()
            if label.startswith("(") and label.endswith(")"):
                label = label[1:-1]
            out.append({"value": m.group(1), "label": label})
    return out


# Inline value labels, as free-form docs write them: "(0 = disabled, 1 = enabled)".
INLINE_CHOICE_RE = re.compile(r"\b(\d{1,2})\s*=\s*([A-Za-z][^,;)\n]{0,44})")
BINARY_PHRASE_RE = re.compile(r"enable\s*(?:or|/)\s*disable|disable\s*(?:or|/)\s*enable"
                              r"|true\s*(?:or|/)\s*false", re.I)


def _inline_choices(text: str) -> list[dict]:
    """Value labels written into the prose.

    Worth mining: it is the only description of what a module option's numbers
    mean, and it distinguishes a real 0/1 switch from something like
    ReviveBotWhenSummoned, which says "Enable/Disable" but takes 0, 1 or 2.
    """
    seen = {}
    for value, label in INLINE_CHOICE_RE.findall(text or ""):
        label = label.strip().rstrip(".").strip()
        if value not in seen and label:
            seen[value] = label
    return [{"value": v, "label": l} for v, l in sorted(seen.items(), key=lambda kv: int(kv[0]))]


def infer_type(option: dict) -> None:
    """Decide what widget an option deserves, erring towards a plain text box."""
    doc = option["doc"]
    value, quoted = option["value"], option["quoted"]
    default_text = doc.get("Default", "")
    values_text = doc.get("Values", "")
    described = " ".join(doc.get(k, "") for k in ("Description", "Note", "Important")).lower()

    # A Values block is a genuine enumeration. A Default block sometimes is too
    # (GM.LoginState documents 0/1/2 there), but for a block covering several
    # options it lists one default per option - "1 - (Rate.XP.Quest)" - which is
    # not a choice list at all. Those are recognised by their labels naming the
    # options the block documents.
    choices = _enumerated(values_text)
    if not choices:
        candidate = _enumerated(default_text)
        siblings = {option["name"], *option.get("documented_with", [])}
        if candidate and not any(c["label"].split()[0].strip("()") in siblings
                                 for c in candidate):
            choices = candidate
    if len(choices) < 2:
        choices = []
    if not choices:
        # free-form docs describe their values in the description instead
        inline = _inline_choices(doc.get("Description", ""))
        if len(inline) >= 2 and all(int(c["value"]) <= 20 for c in inline):
            choices = inline
    option["choices"] = choices

    numeric = re.fullmatch(r"-?\d+", value or "")
    floaty = re.fullmatch(r"-?\d*\.\d+", value or "")

    bitmask = any(word in described for word in BITMASK_WORDS)
    labels = " ".join(c["label"].lower() for c in choices)

    # A documented range means more values are valid than the labelled ones, so
    # the labels are hints and the field stays numeric. "13 - TBC must be
    # completed / 0 - always available / 1-12, 14-18 - some other stage" is a
    # number from 0 to 18, not a choice of two.
    ranged = bool(re.search(r"\b\d{1,4}\s*[-–]\s*\d{1,4}\b",
                            (default_text or "") + "\n" + (values_text or "")))

    numbers = sorted({int(c["value"]) for c in choices
                      if re.fullmatch(r"-?\d+", c["value"])})

    # A binary phrasing only means binary when no larger value is mentioned
    # anywhere in the documentation; several module options say
    # "Enable/Disable" and then accept 0, 1 or 2.
    bigger = any(int(m) > 1 for m in re.findall(r"\b(\d{1,3})\b",
                                                doc.get("Description", "")))
    phrased_binary = (not quoted and numeric and not choices and not bitmask
                      and not bigger
                      and BINARY_PHRASE_RE.search(doc.get("Description", "")))

    # A 0/1 pair is a toggle only when both labels are plainly on/off. When a
    # label says something specific - "0 = GM only", "1 = always" - a toggle
    # reading "enabled/disabled" would misdescribe it, so it stays a dropdown.
    generic_pair = (len(choices) == 2
                    and {c["value"] for c in choices} == {"0", "1"}
                    and all(any(c["label"].lower().lstrip("( ").startswith(w)
                                for w in BOOL_WORDS) for c in choices))

    named_switch = (not quoted and value in ("0", "1") and not choices
                    and not bitmask and not ranged
                    and SWITCH_NAME_RE.search(option["name"]))

    if not quoted and numeric and generic_pair and not bitmask and not ranged:
        option["type"] = "bool"
    elif phrased_binary or named_switch:
        option["type"] = "bool"
    elif (not quoted and numeric and len(choices) > 1 and not bitmask
            and not ranged
            and all(re.fullmatch(r"-?\d+", c["value"]) for c in choices)):
        option["type"] = "enum"
    elif quoted:
        option["type"] = "string"
    elif floaty:
        option["type"] = "float"
    elif numeric:
        option["type"] = "int"
    else:
        option["type"] = "string"

    rng = doc.get("Range", "")
    m = re.search(r"(-?\d+)\s*[-–toand ]+\s*(-?\d+)", rng)
    if m:
        option["min"], option["max"] = m.group(1), m.group(2)
    else:
        # Ranges are often written into the Default block instead of a Range
        # key - "0-12, 14-18" - so the bounds are taken from there, widened to
        # include the documented default and any labelled value so none of them
        # becomes unselectable.
        bounds = set()
        for low, high in re.findall(r"\b(\d{1,4})\s*[-–]\s*(\d{1,4})\b", default_text):
            bounds.update((int(low), int(high)))
        if bounds and numeric:
            bounds.add(int(value))
            bounds.update(numbers)
            default_num = re.match(r"^-?\d+$", (option.get("default") or "").strip())
            if default_num:
                bounds.add(int(option["default"]))
            if max(bounds) > min(bounds):
                option["min"], option["max"] = str(min(bounds)), str(max(bounds))

    # the plain default, when the Default line is a bare value rather than prose
    first = (default_text or "").splitlines()[0].strip() if default_text else ""
    bare = re.match(r'^("?[^"\s]*"?)(?:\s*[-–]?\s*\(.*\))?$', first)
    option["default"] = bare.group(1) if bare else first


def _merge_free(doc: dict, free: list[str]) -> dict:
    """Use collected plain-comment text as the description when there is none."""
    if free and not doc.get("Description"):
        doc["Description"] = "\n".join(free)
    return doc


def parse(path: Path) -> dict:
    """Sections, options, and the documentation attached to each."""
    text = Path(path).read_text(errors="replace")
    lines = text.splitlines()

    sections: list[dict] = []
    current = {"name": "", "options": []}
    options_by_name: dict[str, dict] = {}

    pending_names: list[str] = []
    pending_doc: dict[str, str] = {}
    pending_free: list[str] = []
    last_key = None
    after_rule = False
    just_assigned = False
    commented_out: set[str] = set()

    def flush_section():
        if current["options"] or current["name"]:
            sections.append(current)

    for number, line in enumerate(lines, 1):
        if RULE_RE.match(line):
            after_rule = True
            # a rule ends whatever block was being collected
            pending_names, pending_doc, pending_free, last_key = [], {}, [], None
            continue

        if line.startswith("#"):
            if just_assigned:            # a new block begins
                pending_names, pending_doc, pending_free, last_key = [], {}, [], None
                just_assigned = False

            cm = COMMENTED_ASSIGN_RE.match(line)
            if cm:
                commented_out.add(cm.group(1))

            bx = BOXED_RE.match(line)
            if bx:
                flush_section()
                current = {"name": bx.group(1).strip(), "options": []}
                pending_names, pending_doc, pending_free, last_key = [], {}, [], None
                after_rule = False
                continue

            if after_rule:
                sm = SECTION_RE.match(line)
                if sm and not META_RE.match(line) and not NAME_RE.match(line):
                    flush_section()
                    current = {"name": sm.group(1).strip(), "options": []}
                    pending_names, pending_doc, pending_free, last_key = [], {}, [], None
                    after_rule = False
                    continue
            after_rule = False

            nm = NAME_RE.match(line)
            if nm:
                pending_names.append(nm.group(1))
                last_key = None
                continue
            mm = META_RE.match(line)
            if mm:
                last_key = mm.group(1).strip()
                pending_doc[last_key] = mm.group(2).rstrip()
                continue
            cont = CONT_RE.match(line)
            if cont and last_key:
                pending_doc[last_key] += "\n" + cont.group(1).rstrip()
                continue

            # Anything else is a plain comment. Modules document their options
            # with these rather than the core's indented table, so they are kept
            # and used as the description when no structured one turns up.
            body = line[1:].strip()
            if body:
                lm = LOOSE_META_RE.match(body)
                if lm:
                    key = "Note" if lm.group(1) == "NOTE" else lm.group(1)
                    key = "Example" if key == "Examples" else key
                    pending_doc[key] = ((pending_doc.get(key, "") + "\n")
                                        if key in pending_doc else "") + lm.group(2).strip()
                    last_key = None
                else:
                    pending_free.append(body)
            continue

        after_rule = False

        if INI_SECTION_RE.match(line) or not line.strip():
            continue

        am = ASSIGN_RE.match(line)
        if not am:
            continue

        name, before, after, raw = am.groups()
        value, quoted = _strip_quotes(raw)
        option = {
            "name": name,
            "value": value,
            "raw": raw,
            "quoted": quoted,
            "line": number,
            "section": current["name"],
            "doc": _merge_free(dict(pending_doc), pending_free),
            "documented_with": [n for n in pending_names if n != name],
            "align": len(before),
        }
        infer_type(option)   # reads documented_with, so it runs after it is set
        current["options"].append(option)
        options_by_name[name] = option
        just_assigned = True

    flush_section()
    return {
        "path": str(path),
        "sections": [s for s in sections
                     if s["options"] and s["name"].upper() != "SECTION INDEX"],
        "options": options_by_name,
        "commented_out": sorted(commented_out),
        "count": len(options_by_name),
    }


def values_of(path: Path) -> dict:
    """{name: raw value as written}, quotes included."""
    parsed = parse(path)
    return {name: o["raw"] for name, o in parsed["options"].items()}


def set_values(path: Path, changes: dict) -> list[dict]:
    """Write new values in place, touching only the lines that change."""
    original = _read(path)
    lines = original.splitlines()
    applied = []
    for index, line in enumerate(lines):
        am = ASSIGN_RE.match(line)
        if not am:
            continue
        name, before, after, raw = am.groups()
        if name not in changes:
            continue
        old_value, quoted = _strip_quotes(raw)
        new_value = str(changes[name])
        if quoted:
            new_raw = '"' + new_value.strip('"') + '"'
        else:
            new_raw = new_value
        if new_raw == raw:
            continue
        lines[index] = f"{name}{before}={after}{new_raw}"
        applied.append({"name": name, "old": raw, "new": new_raw, "line": index + 1})
    if applied:
        _write(path, lines, original)
    return applied


def diff_against_dist(live: Path, dist: Path) -> dict:
    """Which options the live file has that the shipped one no longer does.

    Options that are present but commented out in the shipped file count as
    known - they are optional settings, not removed ones.
    """
    live_parsed, dist_parsed = parse(live), parse(dist)
    live_names = set(live_parsed["options"])
    dist_names = set(dist_parsed["options"])
    known = dist_names | set(dist_parsed["commented_out"])

    removed = sorted(live_names - known)
    added = sorted(dist_names - live_names)
    return {
        "live_count": len(live_names),
        "dist_count": len(dist_names),
        "removed": [{"name": n, "value": live_parsed["options"][n]["raw"],
                     "section": live_parsed["options"][n]["section"]} for n in removed],
        "added": [{"name": n, "value": dist_parsed["options"][n]["raw"],
                   "section": dist_parsed["options"][n]["section"],
                   "description": dist_parsed["options"][n]["doc"].get("Description", "")}
                  for n in added],
        "kept": sorted(live_names & dist_names),
    }


def rebuild_from_dist(live: Path, dist: Path) -> tuple[str, dict]:
    """The shipped file with your values written into it.

    Rebuilding rather than patching is what makes obsolete options disappear
    and new ones appear at their documented defaults, with the current release's
    comments and ordering. Every value whose option still exists is preserved.
    """
    diff = diff_against_dist(live, dist)
    live_values = values_of(live)
    original = _read(dist)
    lines = original.splitlines()

    changed = []
    for index, line in enumerate(lines):
        am = ASSIGN_RE.match(line)
        if not am:
            continue
        name, before, after, raw = am.groups()
        if name not in live_values:
            continue
        mine = live_values[name]
        _, dist_quoted = _strip_quotes(raw)
        _, mine_quoted = _strip_quotes(mine)
        if dist_quoted and not mine_quoted:
            mine = '"' + mine + '"'
        elif not dist_quoted and mine_quoted:
            mine = mine.strip('"')
        if mine == raw:
            continue
        lines[index] = f"{name}{before}={after}{mine}"
        changed.append({"name": name, "dist": raw, "yours": mine})

    newline = "\r\n" if "\r\n" in original else "\n"
    return newline.join(lines) + newline, {**diff, "preserved": changed}


def _read(path: Path) -> str:
    with open(path, "r", errors="replace", newline="") as fh:
        return fh.read()


def _write(path: Path, lines: list[str], original: str) -> None:
    newline = "\r\n" if "\r\n" in original else "\n"
    tmp = Path(str(path) + ".acbuild.tmp")
    with open(tmp, "w", newline="") as fh:
        fh.write(newline.join(lines) + newline)
    tmp.replace(path)
