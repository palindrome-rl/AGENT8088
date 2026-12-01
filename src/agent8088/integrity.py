"""What is still broken in the pages a run delivered, said at the end of the run.

The write check records a page that points at a file that was never written, or a script that does not parse, and the
completion check sends the final reply back once for it. A run that never reaches a normal final reply (output cut off
repeatedly, empty replies, a stop for repeated calls) skips that check, and its summary read as if the work were done.
This module turns the recorded problems, plus one more check the write check does not make, into one line for the end-of-run
notes, so every way a run can finish says what does not work.

The extra check: two classic scripts of one page that both declare the same name with const, let or class. The browser
refuses the second script with a SyntaxError and the page does nothing. Module scripts have their own scope, so they are skipped.
Nothing here runs code or changes a file.
"""
from __future__ import annotations

import re
from pathlib import Path

PAGE_SUFFIXES = (".html", ".htm")
_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']([^"'#?]+)""", re.IGNORECASE)
_MODULE_RE = re.compile(r"""\btype\s*=\s*["']?module""", re.IGNORECASE)
_LEXICAL_RE = re.compile(r"^(?:const|let|class)\s+([A-Za-z_$][\w$]*)", re.MULTILINE)
_REMOTE_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//)", re.IGNORECASE)
MAX_ITEMS = 4
MAX_ITEM_CHARS = 220


def _classic_scripts(page: Path, text: str) -> list[tuple[str, str]]:
    """(label, source) of each classic script the page runs, in order: inline ones and local files it loads."""
    scripts: list[tuple[str, str]] = []
    for attrs, body in _SCRIPT_RE.findall(text):
        if _MODULE_RE.search(attrs):
            continue
        src = _SRC_RE.search(attrs)
        if src:
            ref = src.group(1)
            if _REMOTE_RE.match(ref):
                continue
            path = page.parent / ref
            try:
                scripts.append((Path(ref).name, path.read_text(encoding="utf-8-sig", errors="replace")))
            except OSError:
                continue
        elif body.strip():
            scripts.append((f"{page.name} (inline script)", body))
    return scripts


def duplicate_declarations(page: Path) -> str:
    """`game.js declares WIDTH again (first in constants.js)` for a page whose classic scripts redeclare a name, or ""."""
    if page.suffix.lower() not in PAGE_SUFFIXES:
        return ""
    try:
        text = page.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""
    first_seen: dict[str, str] = {}
    for label, source in _classic_scripts(page, text):
        own = set(_LEXICAL_RE.findall(source))
        for name in sorted(own):
            if name in first_seen and first_seen[name] != label:
                return f"{label} declares {name} again (first in {first_seen[name]}), so the page stops at load"
        for name in own:
            first_seen.setdefault(name, label)
    return ""


def exit_problems(write_problems: dict, pages: list) -> str:
    """One note for the end of a run, or "" when nothing the checks know of is broken.

    `write_problems` is the write check's ledger (path -> problem); `pages` the pages this run wrote."""
    items: list[str] = []
    for path, problem in write_problems.items():
        items.append(f"{Path(str(path)).name}: {problem}")
    for page in pages:
        try:
            found = duplicate_declarations(Path(str(page)))
        except (OSError, ValueError):
            found = ""
        if found:
            items.append(found)
    items = [item[:MAX_ITEM_CHARS] for item in items]
    if not items:
        return ""
    more = f" (and {len(items) - MAX_ITEMS} more)" if len(items) > MAX_ITEMS else ""
    return "Not working as delivered: " + "; ".join(items[:MAX_ITEMS]) + more + "."
