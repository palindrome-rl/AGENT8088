"""Undo one layer of JSON quoting that a model added to a tool argument's value.

Some models, given a tool call format that carries each argument as raw text (Qwen-style
`<parameter=mode>...</parameter>`), write every value as a JSON string anyway: `"overwrite"`
with its quotes, and a whole file as one quoted line with `\\n` escapes. The server's parser
passes that text through unchanged, so `mode` arrived as ` "overwrite"` and was refused three
times, and the file was then written as a single line holding literal backslash-n sequences.

Two narrow repairs, each only where the quoted form cannot be what the model meant:

- A short single-token value wrapped in one pair of matching quotes (`"overwrite"`, `'append'`,
  `"notes.txt"`) loses the quotes. Arguments where quotes carry meaning (a search query's exact
  phrase, a shell command, text to match or insert) are never touched.
- A write_file `content` that is, as a whole, one JSON string literal on a single line whose
  decoded text has line breaks is decoded. A `.json` file is left alone, since a JSON string
  is valid content there.
"""

from __future__ import annotations

import json
import re

# Arguments whose quotes can be meaningful: an exact-phrase query, a shell command, code, text to
# find or insert. Their values are passed through exactly as they came.
_KEEP_QUOTES = frozenset({
    "query", "q", "pattern", "command", "check", "code", "script", "content", "old_string",
    "new_string", "text", "task", "prompt", "message", "goal", "question", "body", "input",
    "value", "regex", "expression", "selector", "args", "arguments", "data", "json",
})

# One token, no spaces: a mode, an action, a file name or a path.
_QUOTED_TOKEN = re.compile(r"""^\s*(["'])([^\s"'`]{1,200})\1\s*$""")

# Tools whose `content` is a whole file's text.
_FILE_CONTENT_TOOLS = frozenset({"write_file"})


def unwrap_token(value):
    """The value without one pair of matching outer quotes, when it is a single quoted token; else unchanged."""
    if not isinstance(value, str):
        return value
    match = _QUOTED_TOKEN.match(value)
    if match:
        return match.group(2)
    return value


def decode_json_string_content(value):
    """The decoded text when `value` is one JSON string literal on a single line holding escaped line breaks.

    Returns None when it is not: a value with a real line break, one that does not parse as a JSON string, or
    one whose decoded text has no line break (a one-line file written in quotes is left as it is)."""
    if not isinstance(value, str) or "\n" in value:
        return None
    stripped = value.strip()
    if len(stripped) < 2 or stripped[0] != '"' or stripped[-1] != '"':
        return None
    try:
        decoded = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(decoded, str) or "\n" not in decoded:
        return None
    return decoded


def normalize(tool: str, args: dict) -> tuple[dict, str]:
    """(arguments with the quoting repairs applied, a note for the tool result or "").

    The caller's dict is never changed: a new one is returned when anything was repaired."""
    if not isinstance(args, dict):
        return args, ""
    fixed = dict(args)
    unwrapped = []
    for key, value in args.items():
        if str(key).startswith("_") or str(key).lower() in _KEEP_QUOTES:
            continue
        new = unwrap_token(value)
        if new is not value and new != value:
            fixed[key] = new
            unwrapped.append(str(key))
    note = ""
    if tool in _FILE_CONTENT_TOOLS:
        filename = str(fixed.get("filename") or fixed.get("path") or "")
        if not filename.lower().endswith(".json"):
            decoded = decode_json_string_content(fixed.get("content"))
            if decoded is not None:
                fixed["content"] = decoded
                note = ("[harness] content arrived as one JSON-quoted line with \\n escapes; it was decoded into "
                        f"{len(decoded.splitlines())} lines before writing. Send file text as plain text, "
                        "not as a quoted JSON string.")
    if not unwrapped and not note:
        return args, ""
    return fixed, note
