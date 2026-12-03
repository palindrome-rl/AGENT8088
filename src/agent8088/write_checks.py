"""Cheap checks of a file the moment it is written: a parse that runs nothing.

A broken file found at the end of a run costs minutes per fix; found on the next turn, it costs one edit. After
write_file or edit_file lands a file, its kind decides the check:

- An empty Python, JSON, JavaScript, HTML, CSV or TSV file is named as empty (an empty __init__.py is normal).
- Python and JSON are parsed.
- JavaScript goes through `node --check`, which parses the file and runs none of it.
- An HTML page's local src and href files must exist next to it (links to other sites, anchors, data: and mailto:
  are not files), and its inline scripts go through `node --check` too.

A JavaScript problem names the line, the column and the line itself, so the fix can be one edit.

Each check is read only and takes well under a second; a file over MAX_BYTES is skipped. The result is one line, or
"" when nothing is wrong or the file is not a kind checked here.
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path

MAX_BYTES = 1_000_000
NODE_TIMEOUT = 5
_JS = (".js", ".mjs", ".cjs")
_PAGE = (".html", ".htm")
_DATA = (".csv", ".tsv")              # only checked for being empty
_MAY_BE_EMPTY = {"__init__.py"}       # an empty package marker is normal
_REF_RE = re.compile(r"""\b(?:src|href)\s*=\s*["']([^"'#][^"']*)["']""", re.IGNORECASE)
_NOT_A_FILE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//|/|\{|\$)", re.IGNORECASE)   # a scheme, protocol-relative, root, template


def check_file(path: Path, node: str | None) -> str:
    """One line describing what is wrong with the file, or ""."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in (".py", ".json", *_JS, *_PAGE, *_DATA):
        return ""
    try:
        if path.stat().st_size > MAX_BYTES:
            return ""
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""
    # An empty file parses cleanly, so nothing else here would say that the content never arrived.
    if not text.strip() and path.name.lower() not in _MAY_BE_EMPTY:
        return "the file is empty"
    if suffix in _DATA:
        return ""
    if suffix == ".py":
        try:
            ast.parse(text, filename=path.name)
        except SyntaxError as exc:
            return f"line {exc.lineno}: {exc.msg}"
        return ""
    if suffix == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            return f"line {exc.lineno}: {exc.msg}"
        return ""
    if suffix in _JS:
        return _node_check(path, node)
    problems = [p for p in (_missing_page_files(path, text), _inline_script_problem(path, text, node)) if p]
    return "; ".join(problems)


def _node_check(path: Path, node: str | None, line_offset: int = 0, label: str = "") -> str:
    """`node --check` on one file: "line L, column C: <error>; the line reads: <source>", or "".

    Small models in our tests, told only "Unexpected token 'catch'", rewrote the whole file around the wrong cause.
    The line and column, and the line itself, let a one-line edit_file fix it. `line_offset` maps a script pulled
    out of a page back to the page's own line numbers."""
    if not node:
        return ""
    try:
        result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=NODE_TIMEOUT,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode == 0:
        return ""
    raw = (result.stderr or result.stdout).splitlines()
    error = next((line.strip() for line in raw if "Error" in line), "")
    if not error:
        error = next((line.strip() for line in reversed(raw) if line.strip()), "it does not parse")
    where = next((i for i, line in enumerate(raw) if re.search(r":\d+\s*$", line.strip())), None)
    line_no = column = None
    source = ""
    if where is not None:
        line_no = int(re.search(r":(\d+)\s*$", raw[where].strip()).group(1)) + line_offset
        if where + 1 < len(raw):
            source = raw[where + 1]
        if where + 2 < len(raw) and "^" in raw[where + 2]:
            column = raw[where + 2].index("^") + 1
    head = label
    if line_no:
        head += f"line {line_no}" + (f", column {column}" if column else "") + ": "
    note = head + error[:160]
    if source.strip():
        note += f"; the line reads: {source.strip()[:120]}"
    return note


# Inline scripts a page runs as JavaScript. A type such as application/json or text/template is data, not code.
_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
_JS_TYPES = ("", "text/javascript", "application/javascript", "module")


def _inline_script_problem(path: Path, text: str, node: str | None) -> str:
    """The first inline <script> in a page that does not parse, located by the page's own line numbers."""
    if not node:
        return ""
    import tempfile
    for match in _SCRIPT_RE.finditer(text):
        attrs, body = match.group(1), match.group(2)
        if re.search(r"\bsrc\s*=", attrs, re.IGNORECASE) or not body.strip():
            continue
        kind = re.search(r"""\btype\s*=\s*["']?([^"'\s>]+)""", attrs, re.IGNORECASE)
        kind = kind.group(1).lower() if kind else ""
        if kind not in _JS_TYPES:
            continue
        offset = text.count("\n", 0, match.start(2))
        suffix = ".mjs" if kind == "module" else ".js"
        try:
            with tempfile.TemporaryDirectory() as scratch:
                script = Path(scratch) / f"inline{suffix}"
                script.write_text(body, encoding="utf-8")
                problem = _node_check(script, node, line_offset=offset, label="inline script, ")
        except OSError:
            continue
        if problem:
            return problem
    return ""


def _missing_page_files(path: Path, text: str) -> str:
    missing = []
    for ref in _REF_RE.findall(text):
        ref = ref.strip().split("?", 1)[0].split("#", 1)[0]
        if not ref or _NOT_A_FILE.match(ref) or ref in missing:
            continue
        if not (path.parent / ref).exists():
            missing.append(ref)
    if not missing:
        return ""
    shown = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
    return f"points at local files that are not there: {shown}"
