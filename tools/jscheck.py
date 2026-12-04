#!/usr/bin/env python3
"""Static checks for static/app.js, because this box has no JS engine.

There is no node, deno or quickjs here and no package manager to get one, so a
real parse is not available. These are the checks that catch the mistakes that
actually happen when appending to a 3500-line single-file SPA:

  1. unbalanced brackets
  2. a top-level name declared twice - `const Data` appended next to an
     existing `const Data` is a SyntaxError that kills the *whole* script, so
     the page renders nothing at all and the failure looks like the server
     being down
  3. a call to something that was never declared - catches a rename that
     missed a reference

Run:  python3 tools/jscheck.py [path]
"""

import pathlib
import re
import sys

# what the browser gives us, plus the DOM and the bits of the standard library
# this file uses; anything else must be declared in the file itself
GLOBALS = {
    "window", "document", "console", "fetch", "location", "history", "navigator",
    "localStorage", "sessionStorage", "setTimeout", "clearTimeout", "setInterval",
    "clearInterval", "requestAnimationFrame", "queueMicrotask",
    "Object", "Array", "String", "Number", "Boolean", "Math", "JSON", "Date",
    "Set", "Map", "WeakMap", "WeakSet", "Promise", "Error", "TypeError", "RegExp",
    "Intl", "Symbol", "BigInt", "Proxy", "Reflect", "URL", "URLSearchParams",
    "encodeURIComponent", "decodeURIComponent", "encodeURI", "decodeURI",
    "parseInt", "parseFloat", "isNaN", "isFinite", "structuredClone",
    "EventSource", "WebSocket", "AbortController", "FormData", "Blob", "File",
    "FileReader", "Image", "Audio", "CustomEvent", "Event", "MutationObserver",
    "IntersectionObserver", "ResizeObserver", "TextEncoder", "TextDecoder",
    "atob", "btoa", "alert", "confirm", "prompt", "crypto", "performance",
    "getComputedStyle", "matchMedia", "scrollTo", "Element", "HTMLElement",
    "Node", "NodeList", "DOMParser", "AggregateError", "globalThis",
}


def strip(src: str) -> str:
    """Blank out comments, strings and regex literals, keeping offsets sane."""
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        if c == "/" and src[i + 1:i + 2] == "/":
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
            continue
        if c == "/" and src[i + 1:i + 2] == "*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append("".join(ch if ch == "\n" else " " for ch in src[i:j]))
            i = j
            continue
        if c in "\"'":
            quote, j = c, i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == quote:
                    j += 1
                    break
                j += 1
            out.append("".join(ch if ch == "\n" else " " for ch in src[i:j]))
            i = j
            continue
        if c == "`":
            # A template literal is mostly prose, and prose containing
            # "... tables (" would otherwise read as a call. Keep only what is
            # inside ${...}, which is the sole part that is code.
            j = i + 1
            out.append(" ")
            while j < n:
                if src[j] == "\\":
                    out.append("  ")
                    j += 2
                    continue
                if src[j] == "`":
                    out.append(" ")
                    j += 1
                    break
                if src[j:j + 2] == "${":
                    depth, k = 1, j + 2
                    while k < n and depth:
                        if src[k] == "{":
                            depth += 1
                        elif src[k] == "}":
                            depth -= 1
                            if not depth:
                                break
                        k += 1
                    # the expression can hold strings of its own, so recurse
                    out.append("  " + strip(src[j + 2:k]) + " ")
                    j = k + 1
                    continue
                out.append("\n" if src[j] == "\n" else " ")
                j += 1
            i = j
            continue
        if c == "/":
            prev = ""
            for ch in reversed("".join(out)):
                if not ch.isspace():
                    prev = ch
                    break
            if prev in "(,=:[!&|?{};+" or prev == "":
                j, closed = i + 1, False
                while j < n and src[j] != "\n":
                    if src[j] == "\\":
                        j += 2
                        continue
                    if src[j] == "/":
                        closed = True
                        break
                    j += 1
                if closed:
                    j += 1
                    while j < n and src[j].isalpha():
                        j += 1
                    out.append(" " * (j - i))
                    i = j
                    continue
        out.append(c)
        i += 1
    return "".join(out)


def check(path: pathlib.Path) -> int:
    src = path.read_text()
    code = strip(src)
    problems = []

    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = []
    line = 1
    for ch in code:
        if ch == "\n":
            line += 1
        elif ch in pairs:
            stack.append((ch, line))
        elif ch in ")]}":
            if not stack or pairs[stack[-1][0]] != ch:
                problems.append(f"unbalanced {ch!r} at line {line}")
                break
            stack.pop()
    if stack:
        problems.append(f"unclosed {stack[0][0]!r} opened at line {stack[0][1]}")

    # top-level declarations: column zero, so nesting does not confuse it
    declared, seen = set(), {}
    for m in re.finditer(r"^(?:async\s+)?(?:const|let|var|function|class)\s+"
                         r"([A-Za-z_$][\w$]*)", code, re.M):
        name = m.group(1)
        ln = code[:m.start()].count("\n") + 1
        if name in seen:
            problems.append(
                f"{name!r} is declared at top level twice (lines {seen[name]} "
                f"and {ln}) - that is a SyntaxError and stops the entire file "
                f"from running")
        else:
            seen[name] = ln
        declared.add(name)

    # every other declaration form, so the reference check has the full picture
    for pattern in (r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)",
                    r"\bfunction\s+([A-Za-z_$][\w$]*)",
                    r"\bclass\s+([A-Za-z_$][\w$]*)",
                    r"\b([A-Za-z_$][\w$]*)\s*=>",
                    r"\bcatch\s*\(\s*([A-Za-z_$][\w$]*)",
                    r"\bfor\s*\(\s*(?:const|let|var)\s+([A-Za-z_$][\w$]*)"):
        declared.update(m.group(1) for m in re.finditer(pattern, code))
    # destructuring and parameter lists, roughly
    for m in re.finditer(r"(?:const|let|var)\s*[\[{]([^\]}]*)[\]}]\s*=", code):
        declared.update(re.findall(r"[A-Za-z_$][\w$]*", m.group(1)))
    for m in re.finditer(r"function\s*[A-Za-z_$\w]*\s*\(([^)]*)\)", code):
        declared.update(re.findall(r"[A-Za-z_$][\w$]*", m.group(1)))
    for m in re.finditer(r"\(([^()]*)\)\s*=>", code):
        declared.update(re.findall(r"[A-Za-z_$][\w$]*", m.group(1)))

    # anything called that nothing declares
    called = {}
    for m in re.finditer(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(", code):
        name = m.group(1)
        if name in {"if", "for", "while", "switch", "catch", "return", "typeof",
                    "function", "await", "new", "else", "do", "case", "delete",
                    "void", "in", "of", "instanceof", "yield", "async"}:
            continue
        called.setdefault(name, code[:m.start()].count("\n") + 1)
    for name, ln in sorted(called.items(), key=lambda kv: kv[1]):
        if name not in declared and name not in GLOBALS:
            problems.append(f"{name}() is called at line {ln} but never declared "
                            f"- a missed rename?")

    if problems:
        print(f"{path}: {len(problems)} problem(s)")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"{path}: ok ({len(seen)} top-level declarations, "
          f"{len(called)} distinct calls)")
    return 0


if __name__ == "__main__":
    target = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else \
        pathlib.Path(__file__).resolve().parent.parent / "static" / "app.js"
    raise SystemExit(check(target))
