"""Failures a command reports as success: found from the command line and its output, stated in one line.

A model acts on an error it is shown and walks past a plausible result that is wrong. Two cases come up again and
again, and both are decided from facts, not guesses:

- A local HTTP request that got an error page. curl, and PowerShell's request commands with some servers, finish
  with exit status 0 whatever the server answered, so a 404 or 500 page reads like a working endpoint.
- A shell redirect whose file this command left empty: `python report.py > out.csv` exited 0 and out.csv has no
  bytes.

Each check is pure apart from the file sizes it reads, and returns "" when nothing is wrong.
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path

# A command that requests a URL from this machine. A remote URL is left alone: its errors are the site's business.
_REQUEST_TOOL = re.compile(r"(?:^|[\s;&|(])(?:curl|wget|Invoke-WebRequest|Invoke-RestMethod|iwr|irm)(?:\.exe)?\b",
                           re.IGNORECASE)
_LOCAL_URL = re.compile(r"(?:https?://)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?::(?:\d+|\{port\}|\$\w+))?\b",
                        re.IGNORECASE)
_FAILED_EXIT = re.compile(r"(?:^|\n)Command exited with status [1-9]\d*\.?\s*$")
_STATUS_LINE = re.compile(r"^HTTP/\d(?:\.\d)?\s+(\d{3})\b[ \t]*([^\r\n]*)", re.MULTILINE)
# Error pages as the common local servers write them.
_ERROR_PAGES = (
    # python -m http.server
    re.compile(r"<title>Error response</title>.*?Error code:\s*(\d{3})(?:.*?Message:\s*([^<.\n]+))?",
               re.IGNORECASE | re.DOTALL),
    # Flask/Werkzeug, nginx, Apache, many others
    re.compile(r"<title>\s*([45]\d\d)\s+([^<]+?)\s*</title>", re.IGNORECASE),
    re.compile(r"<h1>\s*([45]\d\d)\s+([^<]+?)\s*</h1>", re.IGNORECASE),
)
_EXPRESS_MISSING = re.compile(r"(?:<pre>|^)\s*Cannot (?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (\S+?)\s*(?:</pre>|$)",
                              re.MULTILINE)
_FASTAPI_MISSING = re.compile(r'^\s*\{\s*"detail"\s*:\s*"Not Found"\s*\}\s*$', re.MULTILINE)
_REASONS = {"400": "Bad Request", "401": "Unauthorized", "403": "Forbidden", "404": "Not Found",
            "405": "Method Not Allowed", "500": "Internal Server Error", "502": "Bad Gateway",
            "503": "Service Unavailable"}


def _status(code: str, reason: str = "") -> str:
    reason = " ".join(reason.split())[:60] or _REASONS.get(code, "")
    return f"{code} {reason}".strip()


def http_error_page(command: str, output: str) -> str:
    """"404 Not Found" (or similar) when a successful local request got an error answer, else ""."""
    if not command or not output or not _REQUEST_TOOL.search(command) or not _LOCAL_URL.search(command):
        return ""
    if _FAILED_EXIT.search(output):
        return ""   # the command already failed, so the failure is not quiet
    statuses = _STATUS_LINE.findall(output)
    if statuses:
        # With redirects followed, only the last answer is the one the body belongs to.
        code, reason = statuses[-1]
        return _status(code, reason) if code[0] in "45" else ""
    for pattern in _ERROR_PAGES:
        match = pattern.search(output)
        if match and match.group(1)[0] in "45":
            return _status(match.group(1), match.group(2) or "")
    if _EXPRESS_MISSING.search(output) or _FASTAPI_MISSING.search(output):
        return _status("404")
    return ""


def http_error_note(status: str) -> str:
    return (f"\n[note: the server answered {status}, but the command still succeeded: curl and similar tools "
            "exit 0 for any answer. Unless that answer was what you meant to test, check the URL path and the "
            "server, and use curl -f so an error answer fails the command.]")


# `> file` or `1> file` (not `>>`, `2>`, `&>` or `>&2`): what replaced the file's contents with this command's output.
_REDIRECT = re.compile(r"(?<![0-9&>|<=-])1?>(?![>&|])\s*(\"[^\"]+\"|'[^']+'|[^\s;&|<>()]+)")
_NULL_TARGETS = {"/dev/null", "nul", "$null", "/dev/stdout", "/dev/stderr"}
# A command that is only the redirect (`> f`, `: > f`, `true > f`, `echo -n > f`) means to make an empty file.
_EMPTYING = re.compile(r"^\s*(?::|true|echo\s+-n|printf\s+(?:''|\"\"))?\s*$", re.IGNORECASE)
_CHANGES_DIRECTORY = re.compile(r"(?:^|[\s;&|(])(?:cd|pushd|Set-Location|sl)\s", re.IGNORECASE)


def redirect_targets(command: str) -> list[str]:
    """Files `command` overwrites with standard output through `>`, in order; [] when it is unclear where they are."""
    if not command or _CHANGES_DIRECTORY.search(command):
        return []   # after a cd the relative path no longer says which file it was
    targets = []
    for segment in re.split(r"&&|\|\||;|\n", command):
        match = _REDIRECT.search(segment)
        if not match or _EMPTYING.match(segment[:match.start()]):
            continue
        raw = match.group(1)
        try:
            raw = shlex.split(raw)[0] if raw[0] in "\"'" else raw
        except (ValueError, IndexError):
            continue
        if raw.lower() in _NULL_TARGETS or "$" in raw or "*" in raw:
            continue
        targets.append(raw)
    return list(dict.fromkeys(targets))


def empty_outputs(command: str, output: str, folders: list[Path], since: float) -> list[str]:
    """Redirect targets of a successful command that it left with no bytes, as written in the command."""
    if _FAILED_EXIT.search(output or "") or "Command timed out after" in (output or ""):
        return []
    empty = []
    for raw in redirect_targets(command):
        path = Path(raw)
        candidates = [path] if path.is_absolute() else [folder / path for folder in folders]
        for candidate in candidates:
            try:
                stat = candidate.stat()
            except OSError:
                continue
            if not candidate.is_file() or stat.st_mtime < since:
                continue   # not this command's file
            if stat.st_size == 0:
                empty.append(raw)
            break
    return empty


def empty_output_note(names: list[str]) -> str:
    listed = ", ".join(names[:3])
    verb = "is" if len(names) == 1 else "are"
    return (f"\n[note: the command succeeded, but {listed} {verb} empty: nothing reached the file the output was "
            "sent to. If it should hold results, find out why the command printed nothing before going on.]")
