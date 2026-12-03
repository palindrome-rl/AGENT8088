"""Which harness notes a run's model saw, and whether its next action changed after them.

Agent8088 adds short notes to what the model sees: a line after a tool result ("[agent8088] ..."), a turn of its
own (the model said it would act but called no tool), or a check before the answer is accepted. Each one costs
tokens and often a turn. This report reads saved benchmark runs and counts, per kind of note:

- how often it was sent, in how many runs, and how many characters it added (not for events: their trace
  text records what happened; the note itself is counted as a result note or a turn note)
- what the model did on its next turn: called something different, repeated the call it had just made, or made
  no further call before the run ended
- the grader pass rate of the runs it appeared in, next to the pass rate of all runs

It changes nothing. A note whose next action is almost always unchanged is a candidate to merge or drop; one that
changes the next action is doing its job. Pass rates are correlation only: notes appear in runs that are already
going badly.

Three sources, read from each run's trace export:

- result notes: "[agent8088]" lines appended to a tool's result, outside any untrusted-content frame. The trace
  records each call with its arguments and result, so the next action is exact.
- events: the harness steps the trace records by turn (empty_answer, completion_check, ...). Bookkeeping steps
  that send the model nothing are left out (see BOOKKEEPING). The next action is exact.
- turn notes: harness turns saved in the session's messages. These are counted only: saved messages do not keep a
  reliable turn number (compaction and held answers shift them), so no next action is claimed for them.

    python bench/note_audit.py bench_runs/tier1_x [more run folders...] [--json audit.json] [--min-count 2]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

PREFIX = "[agent8088] "
# Trace steps that record what happened without sending the model anything.
BOOKKEEPING = frozenset({
    "tool_calls", "run_mode", "output_profile", "final_answer", "post_check_held", "routing_decision",
    "tool_exposure", "tool_schema_loaded", "diagnostic_run", "render_evidence", "compaction", "model_error",
    "model_fallback", "restore_point",
})
_UNTRUSTED_RE = re.compile(r"<<<EXTERNAL_UNTRUSTED_CONTENT[^>]*>>>.*?(?:<<<END_UNTRUSTED_CONTENT>>>|\Z)", re.DOTALL)
_QUOTED_RE = re.compile(r"`[^`]*`|\"[^\"]*\"|'[^']*'")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
SIGNATURE_CHARS = 90
TRACE_GLOB = "trace/agent8088-trace-*.json"

OUTCOMES = ("changed", "repeated", "ended")


def signature(note: str) -> str:
    """The kind of a note: its first sentence with numbers, quoted text and paths taken out, so the same note about
    different files or counts groups together."""
    text = note[len(PREFIX):] if note.startswith(PREFIX) else note
    text = _QUOTED_RE.sub("...", text)
    text = _NUMBER_RE.sub("N", text)
    text = re.sub(r"(?:[A-Za-z]:)?[\\/][^\s,;:]+", "PATH", text)
    first = re.split(r"(?<=[.!?])\s", " ".join(text.split()), maxsplit=1)[0]
    # "These parts of the request do not show up ...: (1) <the part>" -- cut before what varies, but keep a short
    # lead-in such as "Time check:" whole.
    colon = first.find(": ", 25)
    if colon != -1:
        first = first[:colon + 1]
    return first[:SIGNATURE_CHARS].rstrip()


def result_notes(result: str) -> list[str]:
    """The harness notes appended to one tool result. Text inside an untrusted-content frame is what a command or
    page printed, so a "[agent8088]" there is never counted."""
    outside = _UNTRUSTED_RE.sub("", result or "")
    notes = []
    for line in outside.splitlines():
        start = line.find(PREFIX)
        if start != -1:
            notes.append(line[start:].strip())
    return notes


def _call_key(call: dict) -> str:
    return json.dumps([call.get("name"), call.get("arguments")], sort_keys=True, default=str)


def _next_calls(calls_by_turn: dict, turn: int) -> list | None:
    later = [t for t in calls_by_turn if t > turn]
    return calls_by_turn[min(later)] if later else None


def _outcome(before: list, after: list | None) -> str:
    if after is None:
        return "ended"
    if before and {_call_key(c) for c in before} & {_call_key(c) for c in after}:
        return "repeated"
    return "changed"


def _new_kind() -> dict:
    return {"count": 0, "chars": 0, "runs": set(), "passed_runs": set(),
            "next": dict.fromkeys(OUTCOMES, 0), "example": ""}


def _add(kinds: dict, source: str, kind: str, text: str, run: str, passed: bool, outcome: str | None) -> None:
    entry = kinds[(source, kind)]
    entry["count"] += 1
    if source != "event":  # an event's trace text is a record of what happened, not what the model was sent
        entry["chars"] += len(text)
    entry["runs"].add(run)
    if passed:
        entry["passed_runs"].add(run)
    if outcome:
        entry["next"][outcome] += 1
    if not entry["example"]:
        entry["example"] = text[:240]


def _steps(trace: dict) -> list:
    """All steps of the run's turns, in order. A session trace may hold several user turns; their steps are
    numbered from zero each time, so each later turn is offset past the one before."""
    steps, offset = [], 0
    for item in trace.get("trace") or []:
        last = -1
        for step in item.get("steps") or []:
            if isinstance(step, dict):
                turn = int(step.get("turn") or 0)
                steps.append({**step, "turn": turn + offset})
                last = max(last, turn)
        offset += last + 1
    return steps


def audit_run(run_dir: Path, kinds: dict) -> bool | None:
    """Add one run's notes to kinds. Returns whether the grader passed it (None when no result was saved)."""
    result = {}
    result_file = run_dir / "result.json"
    if result_file.is_file():
        result = json.loads(result_file.read_text(encoding="utf-8"))
    passed = bool((result.get("grader") or {}).get("passed")) if result else None
    run = str(run_dir)
    for trace_file in sorted((run_dir / "trace").glob("agent8088-trace-*.json")):
        trace = json.loads(trace_file.read_text(encoding="utf-8"))
        steps = _steps(trace)
        calls_by_turn: dict = {}
        for step in steps:
            if step.get("type") == "tool_calls":
                calls_by_turn.setdefault(step["turn"], []).extend(step.get("tools") or [])
        for step in steps:
            kind, turn = step.get("type"), step["turn"]
            if kind == "tool_calls":
                for call in step.get("tools") or []:
                    for note in result_notes(str(call.get("result") or "")):
                        _add(kinds, "result", signature(note), note, run, bool(passed),
                             _outcome([call], _next_calls(calls_by_turn, turn)))
            elif kind not in BOOKKEEPING:
                before = calls_by_turn.get(max((t for t in calls_by_turn if t <= turn), default=-1), [])
                text = str(step.get("content") or kind)
                _add(kinds, "event", kind, text, run, bool(passed), _outcome(before, _next_calls(calls_by_turn, turn)))
        for message in (trace.get("messages") or [])[1:]:
            content = message.get("content")
            if message.get("role") == "user" and isinstance(content, str) and content.startswith(PREFIX):
                _add(kinds, "turn", signature(content), content, run, bool(passed), None)
    return passed


def run_dirs(paths) -> list[Path]:
    """Every saved run under the given folders: a folder whose trace/ holds an Agent8088 trace export. A folder an
    agent happened to call trace/ inside its workspace holds no such file, so it is not taken for a run."""
    found = set()
    for path in map(Path, paths):
        for export in [*path.glob(TRACE_GLOB), *path.rglob(TRACE_GLOB)]:
            if export.parent.name == "trace":
                found.add(export.parent.parent)
    return sorted(found)


def audit(paths) -> dict:
    kinds = defaultdict(_new_kind)
    runs = run_dirs(paths)
    graded = [p for p in (audit_run(r, kinds) for r in runs) if p is not None]
    rows = []
    for (source, kind), entry in kinds.items():
        seen = sum(entry["next"].values())
        rows.append({
            "source": source, "kind": kind, "count": entry["count"], "runs": len(entry["runs"]),
            "chars": entry["chars"] if source != "event" else None,
            "next": entry["next"] if source != "turn" else None,
            "changed_share": (entry["next"]["changed"] / seen) if seen else None,
            "pass_rate": len(entry["passed_runs"]) / len(entry["runs"]) if graded else None,
            "example": entry["example"],
        })
    rows.sort(key=lambda r: (-r["count"], r["source"], r["kind"]))
    return {"runs": len(runs), "graded": len(graded),
            "pass_rate": (sum(graded) / len(graded)) if graded else None, "notes": rows}


def _pct(value) -> str:
    return "-" if value is None else f"{100 * value:.0f}%"


def render(report: dict, min_count: int = 1) -> str:
    lines = [f"{report['runs']} runs, {report['graded']} graded, pass rate of all runs {_pct(report['pass_rate'])}",
             "next = what the model did on its following turn: changed / repeated the same call / ended with no call",
             "pass = grader pass rate of the runs the note appeared in (correlation only)", ""]
    header = f"{'source':<7}{'count':>6}{'runs':>6}{'chars':>8}  {'changed':>8}{'repeat':>7}{'ended':>6}  {'pass':>5}  kind"
    lines += [header, "-" * len(header)]
    for row in report["notes"]:
        if row["count"] < min_count:
            continue
        nxt = row["next"]
        if nxt is None:
            moves = f"{'-':>8}{'-':>7}{'-':>6}"
        else:
            moves = f"{nxt['changed']:>8}{nxt['repeated']:>7}{nxt['ended']:>6}"
        chars = "-" if row["chars"] is None else row["chars"]
        lines.append(f"{row['source']:<7}{row['count']:>6}{row['runs']:>6}{chars:>8}  {moves}  "
                     f"{_pct(row['pass_rate']):>5}  {row['kind']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="+", help="benchmark output folders (searched for saved runs)")
    parser.add_argument("--json", help="also write the full report, with an example of each note, to this file")
    parser.add_argument("--min-count", type=int, default=1, help="leave out kinds seen fewer times than this")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a Windows console cannot print every character a note holds
    report = audit(args.paths)
    if not report["runs"]:
        print("No saved runs found (a run folder holds a trace/ folder).", file=sys.stderr)
        return 1
    print(render(report, args.min_count))
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
