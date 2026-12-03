"""Shaping tool output for the model: denoise, clamp tail-first, read the verdict.

The bug this module exists to prevent: a test run's summary sits on the last
line of the output, the old cap kept `result[:3000]`, and the model was handed a
column of PASSED lines with the verdict cut off. Nothing said the suite failed,
so "did it pass?" got answered from the shape of the visible text.

Three ideas, in the order they apply:

1. `denoise` removes bytes that carry no meaning — colour codes, progress-bar
   redraws, a warning repeated four hundred times. Often this alone brings the
   output under budget, so no truncation happens at all.
2. `clamp` keeps both ends when it must cut, giving most of the budget to the
   tail, because that is where runners put their result. Up to five error
   lines from the cut middle are shown beside the cut marker, with their line
   numbers, inside the same budget. Top-down reads (a source file) opt into
   `keep="head"` and behave as they always did.
3. `detect_verdict` reads the result rather than inferring it, and answers
   "unknown" when it cannot. Head-and-tail is a good guess about where the
   answer lives; it is still a guess, and a guess is what caused the bug.

`denoise` is deliberately not applied to file reads: collapsing repeated lines
in a source file would corrupt text the model then edits from.
"""
from __future__ import annotations

import re
import json
import uuid
from dataclasses import dataclass, field

# CSI sequences (colour, cursor moves) plus the OSC title-setting form. Written
# out rather than using a "strip everything after ESC" shortcut, which eats real
# text when a tool prints a bare 0x1b.
_ANSI_CSI = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]")
_ANSI_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_OTHER = re.compile(r"\x1b[@-Z\\-_]")

# Collapsing two identical lines into one line plus a marker makes the output
# longer, so the floor is three.
_REPEAT_FLOOR = 3

ELISION = "[tool result truncated: {dropped} characters elided — {hint}]"
DEFAULT_HINT = "ask for the middle with read_content"


def strip_ansi(text: str) -> str:
    text = _ANSI_CSI.sub("", text)
    text = _ANSI_OSC.sub("", text)
    return _ANSI_OTHER.sub("", text)


def denoise(text: str) -> str:
    """Remove bytes that carry no information, without touching what does.

    Idempotent: running it on its own output changes nothing, which matters
    because a cached result can pass through here more than once.
    """
    if not text:
        return text

    text = strip_ansi(text.replace("\r\n", "\n"))

    lines = []
    for raw in text.split("\n"):
        # A progress bar rewrites one line with \r; only its final state is
        # information. Everything before the last \r has been overwritten on a
        # real terminal and should not reach the model as separate lines.
        if "\r" in raw:
            raw = raw.rsplit("\r", 1)[-1]
        # Trailing spaces are kept: fixed-width records, expected-output files
        # and `cat -A` checks depend on them. Only a whitespace-only line counts
        # as blank below.
        lines.append(raw)

    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        run = 1
        if not line.strip():
            # Blank lines group with each other even when their (invisible)
            # whitespace differs, now that trailing spaces are kept.
            while index + run < len(lines) and not lines[index + run].strip():
                run += 1
        while index + run < len(lines) and lines[index + run] == line:
            run += 1

        if not line.strip():
            # Any run of blank or whitespace-only lines becomes one separator.
            # Trailing spaces are real data (fixed-width records), so a line is
            # judged blank by strip(), never rewritten to be blank.
            out.append("")
            index += run
            continue

        out.append(line)
        if run >= _REPEAT_FLOOR:
            out.append(f"[previous line repeated {run} times]")
        else:
            out.extend([line] * (run - 1))
        index += run

    return "\n".join(out).strip("\n")


def clamp(text: str, limit: int, keep: str = "tail", head_share: float = 0.25,
          hint: str = DEFAULT_HINT) -> str:
    """Cut `text` to `limit` characters, keeping the end unless told otherwise.

    `keep="tail"` splits the budget head/tail so the model sees both what ran and
    how it came out. `keep="head"` is for output read top-down, where the front
    is the answer and the tail is filler.
    """
    if limit <= 0 or len(text) <= limit:
        return text

    if keep == "head":
        dropped = len(text) - limit
        return text[:limit] + "\n" + ELISION.format(dropped=dropped, hint=hint)

    head_len = max(1, int(limit * head_share))
    tail_len = limit - head_len
    # Error lines from the part that is about to be cut are shown beside the marker. A build or server log
    # often reports its first, causing error in the middle, and a model is far likelier to act on an error it
    # can see than to page back for one. Their room comes out of the kept text, so the budget still holds.
    errors = elided_error_lines(text, head_len, len(text) - tail_len, room=limit // 4)
    if errors:
        # Shrinking both ends only widens the cut part, so every line picked is still inside it.
        head_len = max(1, int((limit - len(errors)) * head_share))
        tail_len = max(1, limit - len(errors) - head_len)
    head, tail = text[:head_len], text[-tail_len:]
    dropped = len(text) - head_len - tail_len
    marker = ELISION.format(dropped=dropped, hint=hint)
    return f"{head}\n{marker}\n{errors}{tail}"


# Lines that report a failure, as compilers, runtimes, package managers and test runners print them. Matched
# per line, anchored where it can be, so a file named error_handler.py or a flag like -Werror is not a hit.
_ERROR_LINE = re.compile(
    r"^\s*(?:Traceback \(most recent call last\)"
    r"|[\w.]*(?:Error|Exception)(?:\[\w+\])?:\s"
    r"|(?:fatal )?error(?:\[\w+\])?\s*:"
    r"|FAIL(?:ED)?\b|ERROR\b|ERR!|npm ERR!|panic:|Uncaught\b|Segmentation fault)"
    r"|\berror\s+(?:TS|CS|C)\d+\s*:"
    r"|:\d+(?::\d+)?:\s*(?:fatal )?error\b"
    r"|\b(?:ENOENT|EADDRINUSE|EACCES|ECONNREFUSED)\b"
    r"|\bcommand not found\b|\bNo such file or directory\b|\bPermission denied\b",
    re.IGNORECASE)
# Summary lines that name errors only to say there were none.
_NO_ERRORS = re.compile(r"\b(?:0|no|zero)\s+(?:errors?|failures?|failed)\b|\berrors?\s*[:=]\s*0\b", re.IGNORECASE)
MAX_ELIDED_ERROR_LINES = 5
_ERROR_LINE_CHARS = 200
_ELIDED_ERRORS_HEADING = "[error lines from the elided part]"


def elided_error_lines(text: str, start: int, end: int, room: int) -> str:
    """Up to five distinct error lines from text[start:end], with their line numbers, as a block that fits `room`.

    Empty when the cut part reports no error, or when even one line would not fit. The first errors are kept,
    because in a build or install log the first is usually the cause and the rest follow from it.
    """
    if end <= start or room <= len(_ELIDED_ERRORS_HEADING) + 20:
        return ""
    # Whole lines only: a line cut by the head or the tail is already partly visible there.
    begin = text.find("\n", start - 1) + 1 if start > 0 else 0
    picked, seen = [], set()
    number = text.count("\n", 0, begin) + 1
    position = begin
    while position < end and len(picked) < MAX_ELIDED_ERROR_LINES:
        stop = text.find("\n", position)
        if stop == -1:
            stop = len(text)
        if stop > end:
            break
        line = text[position:stop].strip()
        if line and _ERROR_LINE.search(line) and not _NO_ERRORS.search(line) and line not in seen:
            seen.add(line)
            shown = line if len(line) <= _ERROR_LINE_CHARS else line[:_ERROR_LINE_CHARS - 3] + "..."
            picked.append(f"line {number}: {shown}")
        position = stop + 1
        number += 1
    while picked:
        block = _ELIDED_ERRORS_HEADING + "\n" + "\n".join(picked) + "\n"
        if len(block) <= room:
            return block
        picked.pop()
    return ""


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------

PASSED, FAILED, UNKNOWN = "passed", "failed", "unknown"


@dataclass(frozen=True)
class Diagnostic:
    """One source location reported by a test runner or compiler."""
    path: str
    line: int
    message: str
    column: int | None = None
    severity: str = "error"

    def as_dict(self) -> dict:
        item = {"path": self.path, "line": self.line, "severity": self.severity,
                "message": self.message}
        if self.column is not None:
            item["column"] = self.column
        return item


@dataclass(frozen=True)
class Verdict:
    """What a command actually reported. `unknown` is a real answer, not a gap."""
    status: str = UNKNOWN
    summary: str = ""
    source: str = ""
    diagnostics: tuple[Diagnostic, ...] = ()

    @property
    def known(self) -> bool:
        return self.status in (PASSED, FAILED)

    def banner(self) -> str:
        if not self.known:
            return ""
        banner = f"[verdict: {self.status.upper()}] {self.summary}"[:MAX_BANNER_SUMMARY].rstrip()
        # The banner sits in front of the clamped output, so it must stay small whatever the output looked like:
        # one 2 MB line that happened to look like "file:12: message" used to make it larger than the whole
        # budget, and the output was then passed on uncut.
        kept = list(self.diagnostics)
        while kept:
            text = json.dumps({"diagnostics": [item.as_dict() for item in kept]},
                              ensure_ascii=False, separators=(",", ":"))
            if len(text) <= MAX_BANNER_DIAGNOSTICS:
                return banner + "\n" + text
            kept.pop()
        return banner


_EXIT_STATUS = re.compile(r"Command exited with status (\d+)")
# "no tests ran" / "collected 0 items" is neither a pass nor a failure, and
# reading it as a pass is exactly the mistake this module is here to stop.
_NO_TESTS = re.compile(r"no tests ran|collected 0 items|Ran 0 tests", re.I)
_DIAGNOSTIC = re.compile(
    r"^\s*(?P<path>.+?):(?P<line>\d+)(?::(?P<column>\d+))?:\s*"
    r"(?:(?P<severity>fatal error|error|warning|note)\s*:\s*)?(?P<message>.+?)\s*$",
    re.I,
)
_TRACEBACK_FRAME = re.compile(r'^\s*File "(?P<path>.+)", line (?P<line>\d+)')
_EXCEPTION = re.compile(r"^(?P<name>[A-Za-z_][\w.]*(?:Error|Exception|Failure))(?::\s*(?P<message>.*))?$")
_MAX_DIAGNOSTICS = 20
MAX_BANNER_SUMMARY = 300           # characters of a runner's summary line kept in the banner
MAX_BANNER_DIAGNOSTICS = 2_000     # characters of diagnostics kept in the banner
_MAX_DIAGNOSTIC_PATH = 260
_MAX_DIAGNOSTIC_MESSAGE = 300


def parse_diagnostics(text: str) -> tuple[Diagnostic, ...]:
    """Extract common source diagnostics without guessing at unfamiliar output."""
    found: list[Diagnostic] = []
    traceback_frame: tuple[str, int] | None = None

    def add(path: str, line: int, message: str, column: int | None = None,
            severity: str = "error") -> None:
        item = Diagnostic(path.strip()[:_MAX_DIAGNOSTIC_PATH], line, message.strip()[:_MAX_DIAGNOSTIC_MESSAGE],
                          column, severity.lower())
        if item.path and item.message and item not in found and len(found) < _MAX_DIAGNOSTICS:
            found.append(item)

    for raw in text.splitlines():
        line = raw.strip()
        frame = _TRACEBACK_FRAME.match(raw)
        if frame:
            traceback_frame = (frame.group("path"), int(frame.group("line")))
            continue
        match = _DIAGNOSTIC.match(raw)
        if match:
            severity = (match.group("severity") or "error").lower()
            add(match.group("path"), int(match.group("line")), match.group("message"),
                int(match.group("column")) if match.group("column") else None, severity)
            continue
        exception = _EXCEPTION.match(line)
        if exception and traceback_frame:
            add(traceback_frame[0], traceback_frame[1],
                exception.group("message") or exception.group("name"))
            traceback_frame = None
    return tuple(found)


_SUMMARY_ERRORS = re.compile(
    r"\b(?:passed|failed|skipped|warnings?|deselected|xfailed|xpassed|total|tests?)\b"
    r"|\berrors?\s*(?:[,;.)=]|in\s+[\d.]+s|$)", re.I)


def _counted(pattern: str, line: str):
    match = re.search(pattern, line, re.I)
    return int(match.group(1)) if match else None


def _scan_line(line: str) -> str | None:
    """Read one line as a runner summary, or return None if it isn't one.

    Failure checks come first so a line reporting both counts ("3 passed;
    1 failed") lands on failed. Counts are compared against zero rather than
    merely matched, because "0 failed" appears in passing cargo output.
    """
    failed = _counted(r"\b(\d+)\s+(?:tests?\s+)?failed\b", line)
    if failed:
        return FAILED
    if re.search(r"\bFAILED\s*\(", line) or re.search(r"test result:\s*FAILED", line, re.I):
        return FAILED
    if re.match(r"\s*(?:---\s*)?FAIL\b", line):
        return FAILED
    # mocha / tap style: "5 passing", "1 failing"
    if _counted(r"^\W*(\d+)\s+failing\b", line):
        return FAILED
    # Go: a failing package prints "FAIL<TAB>pkg 0.02s" (caught above).
    # "N errors" is a failure only on a summary line. Prose such as "handles
    # 1 error case" is not one: it must end the count or sit beside another
    # summary word.
    errors = _counted(r"\b(\d+)\s+errors?\b", line)
    if errors and _SUMMARY_ERRORS.search(line):
        return FAILED

    passed = _counted(r"\b(\d+)\s+(?:tests?\s+)?passed\b", line)
    if passed:
        return PASSED
    if _counted(r"^\W*(\d+)\s+passing\b", line):
        return PASSED
    # Go: "ok  <TAB>pkg<TAB>0.021s" or "ok pkg (cached)".
    if re.match(r"ok\s+\S+\s+(?:[\d.]+s\b|\(cached\))", line):
        return PASSED
    if re.search(r"test result:\s*ok\b", line, re.I):
        return PASSED
    return None


def detect_verdict(text: str) -> Verdict:
    """Report what the output says, or `unknown`. Never infer from vibes.

    A bare "PASSED" line is one test's result, not the suite's, so a summary
    must carry a count. Anything unrecognised stays unknown: an honest gap the
    model can act on beats a confident wrong answer.
    """
    if not text:
        return Verdict()

    diagnostics = parse_diagnostics(text)
    exit_match = _EXIT_STATUS.search(text)
    exit_failed = bool(exit_match) and int(exit_match.group(1)) != 0

    if _NO_TESTS.search(text):
        # A nonzero exit still means the command failed, even with no tests.
        if exit_failed:
            return Verdict(FAILED, exit_match.group(0), source="exit status", diagnostics=diagnostics)
        return Verdict(UNKNOWN, source="no tests ran")

    # unittest prints a bare "OK" with no counts. On its own that is far too
    # weak a signal, so it only counts as a verdict under a "Ran N tests" line.
    ran_tests = bool(re.search(r"\bRan \d+ tests?\b", text))

    for line in reversed(text.split("\n")):
        line = line.strip()
        if not line:
            continue
        status = _scan_line(line)
        if status is None:
            if ran_tests and re.fullmatch(r"OK(?:\s*\(.*\))?", line):
                status = PASSED
            else:
                continue
        # A summary claiming success under a nonzero exit is not success: a
        # later command in the same shell failed, and saying "passed" here
        # would hide it.
        if status == PASSED and exit_failed:
            return Verdict(FAILED, f"{line} (but {exit_match.group(0)})",
                           source="summary + exit status", diagnostics=diagnostics)
        return Verdict(status, line, source="summary line",
                       diagnostics=diagnostics if status == FAILED else ())

    if exit_failed:
        return Verdict(FAILED, exit_match.group(0), source="exit status", diagnostics=diagnostics)
    return Verdict()


# ---------------------------------------------------------------------------
# Keeping the whole thing
# ---------------------------------------------------------------------------

@dataclass
class OutputStore:
    """Full tool outputs, addressable so the elided middle stays retrievable.

    Bounded because a long session would otherwise hold every byte a command
    ever printed; the oldest entries drop out first.
    """
    max_entries: int = 40
    _texts: dict = field(default_factory=dict)
    _order: list = field(default_factory=list)

    def put(self, tool: str, text: str) -> str:
        ref = f"{tool}-{uuid.uuid4().hex[:8]}"
        self._texts[ref] = text
        self._order.append(ref)
        while len(self._order) > self.max_entries:
            self._texts.pop(self._order.pop(0), None)
        return ref

    def refs(self) -> list:
        return list(self._order)

    def get(self, ref: str):
        return self._texts.get(ref)

    def window(self, ref: str, offset: int = 0, length: int = 2_000):
        text = self._texts.get(ref)
        if text is None:
            return None
        offset = max(0, offset)
        chunk = text[offset:offset + max(1, length)]
        end = offset + len(chunk)
        return {
            "text": chunk,
            "total": len(text),
            "offset": offset,
            "next_offset": end if end < len(text) else None,
        }
