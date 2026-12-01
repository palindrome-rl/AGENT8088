"""Recover the arguments of a tool call that a strict JSON parse rejects, without guessing.

Small models write arguments that are almost JSON: a key without quotes after a long string value, single quotes, the
harness's own `✿ARGS✿:` marker in front, a sentence after the closing brace. The call is clear; only the syntax is off,
and the model's usual reaction to the parse error is to send the same text again.

This is a fallback that runs only after the strict parses failed. It accepts a result only when:
  * one complete object is found (balanced braces, outside strings), so a reply cut off in the middle of a value never
    becomes a file with half its content;
  * nothing but prose follows it (a second object or more JSON after it means the text is not one call);
  * the repaired text then parses as a JSON object.
Otherwise it returns None and the caller keeps the original error. It repairs syntax only and never invents a value.
"""
from __future__ import annotations

import json
import re

_MARKER_RE = re.compile(r"^[\s\W_]*ARGS[\s:✿_*]*", re.IGNORECASE)
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _object_span(text: str) -> tuple[int, int] | None:
    """(start, end) of the first complete {...} in `text`, string-aware (single or double quotes), or None."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    quote = ""
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return start, index + 1
    return None


def _repair(obj: str) -> str:
    """Quote bare keys and turn single-quoted strings into double-quoted ones; strings are copied untouched."""
    out: list[str] = []
    i, n = 0, len(obj)
    while i < n:
        ch = obj[i]
        if ch == '"':
            j = i + 1
            while j < n and obj[j] != '"':
                j += 2 if obj[j] == "\\" else 1
            out.append(obj[i:j + 1])
            i = j + 1
        elif ch == "'":
            j = i + 1
            while j < n and obj[j] != "'":
                j += 2 if obj[j] == "\\" else 1
            body = obj[i + 1:j].replace("\\'", "'")
            out.append(json.dumps(body, ensure_ascii=False))
            i = j + 1
        elif ch.isalpha() or ch == "_":
            match = _IDENT_RE.match(obj, i)
            word = match.group(0)
            after = obj[match.end():].lstrip()
            before = "".join(out).rstrip()[-1:]
            if after.startswith(":") and before in ("{", ","):
                out.append(json.dumps(word))
            else:
                out.append(word)
            i = match.end()
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def recover(raw: str):
    """The arguments object in `raw`, repaired, or None when it cannot be done safely."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    marker = _MARKER_RE.match(text)
    if marker and text[marker.end():marker.end() + 1] in ("{", ""):
        text = text[marker.end():]
    span = _object_span(text)
    if span is None:
        return None
    start, end = span
    if text[:start].strip():            # something other than the marker came first
        return None
    rest = text[end:].strip()
    if rest[:1] in ("{", "[", ",", '"', "'"):   # more JSON after it: not one call
        return None
    try:
        parsed = json.loads(_repair(text[start:end]), strict=False)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None
