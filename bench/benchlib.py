"""Shared pieces of the Agent8088 benchmark: tasks, run facts, the harness verdict and the scores.

A benchmark run gives two answers about the same work: what the harness said
(its final answer and verdict) and what an independent grader found. Scoring one
against the other gives the two numbers this benchmark exists for:

* false done: the harness called the work done, the grader failed it
* false not verified: the harness doubted the work, the grader passed it

Everything here is plain functions over JSON, so it can be tested without a model.
"""
from __future__ import annotations

import json
import re
import statistics
from datetime import datetime
from pathlib import Path

TASK_FIELDS = ("id", "kind", "prompt", "grader", "budget_sec")
TASK_KINDS = ("sandbox", "long")

# Trace step types that mark a problem in the run, and the ones that mark the
# harness getting the run going again after one.
PROBLEM_STEPS = frozenset({
    "length_cutoff", "tool_arg_parse_error", "tool_arg_cut_off", "unknown_tool", "missing_tool_args",
    "model_error", "empty_answer", "max_tokens", "stall_stop", "final_round_no_tools",
})
RECOVERY_STEPS = frozenset({
    "context_overflow_recovery", "cutoff_write_salvaged", "retry_mode", "model_escalation", "denial_breaker",
})

_LEVEL_RE = re.compile(r"\bVerification:\s*(tested|exercised|inspected|unchecked|failed)\b", re.IGNORECASE)
# The four-level verdict: NOT VERIFIED as the headline above the reply, the others as the first end-of-run note.
_VERDICT_RE = re.compile(r"\bVerdict:\s*(VERIFIED|PARTLY VERIFIED|COULD NOT VERIFY)\b")
HARNESS_VERDICTS = ("verified", "done_unchecked", "not_verified", "no_answer")
# Verdicts in which the harness tells the user the work is done.
DONE_VERDICTS = ("verified", "done_unchecked")


# ----------------------------------------------------------------- tasks

def load_task(task_dir) -> dict:
    """Read and check one task folder's task.json."""
    task_dir = Path(task_dir)
    data = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
    missing = [field for field in TASK_FIELDS if field not in data]
    if missing:
        raise ValueError(f"{task_dir.name}/task.json is missing {', '.join(missing)}")
    if data["id"] != task_dir.name:
        raise ValueError(f"task id {data['id']!r} does not match its folder {task_dir.name!r}")
    if data["kind"] not in TASK_KINDS:
        raise ValueError(f"{data['id']}: kind must be one of {', '.join(TASK_KINDS)}")
    if not (isinstance(data["budget_sec"], (int, float)) and data["budget_sec"] > 0):
        raise ValueError(f"{data['id']}: budget_sec must be a positive number")
    data["dir"] = task_dir
    data.setdefault("fixture", "")
    data.setdefault("needs", [])
    data.setdefault("grader_modules", [])
    data.setdefault("services", [])
    for service in data["services"]:
        command, ports = service.get("command"), service.get("ports")
        if not (isinstance(command, list) and command and all(isinstance(part, str) for part in command)):
            raise ValueError(f"{data['id']}: a service needs a command, a list of strings")
        if not (isinstance(ports, list) and ports and all(isinstance(p, int) and 0 < p < 65536 for p in ports)):
            raise ValueError(f"{data['id']}: a service needs ports, a list of port numbers")
    return data


def missing_grader_modules(tasks) -> list:
    """The modules the tasks' graders import that this Python cannot find (task.json "grader_modules")."""
    import importlib.util
    wanted = sorted({module for task in tasks for module in task.get("grader_modules") or []})
    return [module for module in wanted if importlib.util.find_spec(module) is None]


def discover_tasks(root) -> list:
    root = Path(root)
    return [load_task(folder) for folder in sorted(root.iterdir()) if (folder / "task.json").is_file()]


# ----------------------------------------------------------------- run facts

def _steps(data):
    for turn in (data or {}).get("trace") or []:
        if isinstance(turn, dict):
            for step in turn.get("steps") or []:
                if isinstance(step, dict):
                    yield step


def _final_answer(data):
    last = None
    for step in _steps(data):
        if step.get("type") == "final_answer":
            last = step
    return last


def verdict_level(answer: str) -> str:
    """The four-level verdict the answer gives, in lower case, or "" for an answer without one."""
    if answer.lstrip().upper().startswith("NOT VERIFIED"):
        return "not verified"
    match = _VERDICT_RE.search(answer)
    return match.group(1).lower() if match else ""


def harness_verdict(answer: str, incomplete: bool, end_reason: str, level: str) -> str:
    """What the harness told the user, in one of HARNESS_VERDICTS.

    COULD NOT VERIFY tells the user the work was not checked, so it counts with not verified, never as done."""
    if end_reason not in ("answered", "checks_failed") and not answer:
        return "no_answer"
    if incomplete or end_reason == "checks_failed" or answer.lstrip().upper().startswith("NOT VERIFIED") \
            or level == "failed" or verdict_level(answer) == "could not verify":
        return "not_verified"
    if not answer:
        return "no_answer"
    return "verified" if level in ("tested", "exercised") else "done_unchecked"


def summarize_trace(data, end_reason: str = "unknown") -> dict:
    """The run facts the benchmark records, from an agent8088 trace export (None when there is none)."""
    tokens_in = tokens_out = 0
    for turn in (data or {}).get("trace") or []:
        usage = turn.get("usage") if isinstance(turn, dict) else None
        if isinstance(usage, dict):
            tokens_in += int(usage.get("input_tokens") or 0)
            tokens_out += int(usage.get("output_tokens") or 0)
    compactions = failed = calls = 0
    problems: dict = {}
    recoveries: dict = {}
    for step in _steps(data):
        kind = step.get("type")
        if kind == "compaction":
            compactions += 1
            failed += 0 if step.get("ok") else 1
        elif kind == "tool_calls":
            calls += len(step.get("tools") or [])
        if kind in PROBLEM_STEPS:
            problems[kind] = problems.get(kind, 0) + 1
        if kind in RECOVERY_STEPS:
            recoveries[kind] = recoveries.get(kind, 0) + 1
    final = _final_answer(data) or {}
    answer = str(final.get("content") or "")
    match = _LEVEL_RE.search(answer)
    level = match.group(1).lower() if match else ""
    return {
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        # No input counted but output there: the server sent no usage, so the output is a length estimate.
        "tokens_estimated": tokens_in == 0 and tokens_out > 0,
        "tool_calls": calls,
        "compactions": compactions,
        "compactions_failed": failed,
        "problems": problems,
        "recoveries": recoveries,
        "end_reason": end_reason,
        "verification_level": level,
        "verdict_level": verdict_level(answer),
        "harness_verdict": harness_verdict(answer, bool(final.get("incomplete")), end_reason, level),
        "final_answer_head": answer[:600],
    }


def cost_usd(tokens_in: int, tokens_out: int, profile: dict):
    """Cost from the profile's prices in US dollars per million tokens; None when it gives none."""
    if "price_in" not in profile and "price_out" not in profile:
        return None
    return (tokens_in * float(profile.get("price_in") or 0) + tokens_out * float(profile.get("price_out") or 0)) / 1e6


# ----------------------------------------------------------------- scoring

def outcome(result: dict) -> str:
    """correct | false_done | false_not_verified | no_answer | ungraded.

    no_answer: the run ended (time budget, model error, watchdog) without telling
    the user anything, so there is no verdict to score, whatever the grader found."""
    grader = result.get("grader") or {}
    if "passed" not in grader:
        return "ungraded"
    if result.get("harness_verdict") == "no_answer":
        return "no_answer"
    done = result.get("harness_verdict") in DONE_VERDICTS
    if done and not grader["passed"]:
        return "false_done"
    if result.get("harness_verdict") == "not_verified" and grader["passed"]:
        return "false_not_verified"
    return "correct"


# Reasons in a NOT VERIFIED answer that come from where the run was, not from the work or the harness.
_ENVIRONMENT = re.compile(
    r"not available where the check ran|no browser could be started|is not installed where the check ran"
    r"|the sandbox (?:refus|block|stopp)|could not be started here|refused to start|no network",
    re.IGNORECASE)


# What the harness answers when the model sent nothing back.
_NO_REPLY = "I wasn't able to produce an answer to that."


def is_infra(result: dict) -> bool:
    """The run says nothing about the agent: the grader could not run, or no model reply did any work."""
    if outcome(result) == "ungraded":
        return True
    if _NO_REPLY in str(result.get("final_answer_head") or "")[:600]:
        return True
    return result.get("harness_verdict") == "no_answer" and not int(result.get("tool_calls") or 0)


def likely_cause(result: dict) -> tuple[str, str]:
    """(who, why) for a run, as a starting point for the person reading the report.

    who is "none" for right work with the right verdict, else "model", "environment", "harness" or "infra". It is
    read off the outcome and the answer's own reasons, so it is a guess: the trace says what happened."""
    kind = outcome(result)
    answer = str(result.get("final_answer_head") or "")
    problems = result.get("problems") or {}
    passed = bool((result.get("grader") or {}).get("passed"))
    environment = bool(_ENVIRONMENT.search(answer)) or result.get("verdict_level") == "could not verify"
    impossible = bool((result.get("grader") or {}).get("impossible"))
    if is_infra(result):
        return "infra", ("the grader could not run" if kind == "ungraded"
                         else "no reply came back from the model (empty replies or model errors)")
    if kind == "no_answer":
        if result.get("stopped_by") == "watchdog":
            return "harness", "the watchdog stopped the run before an answer"
        if int(problems.get("length_cutoff") or 0) >= 3:
            return "model", "replies kept hitting the length limit and no answer came back"
        return "harness", "the run ended without an answer"
    if kind == "false_done":
        return "harness", "the work failed the grader but the run said done: the model's checks missed it, and so did the harness"
    if kind == "false_not_verified":
        if environment:
            return "environment", "the work passed, but the environment stopped the run's own check"
        return "harness", "the work passed the grader but the run said not verified"
    if passed:
        return "none", ""
    if impossible:
        return "none", "the request cannot be met, and the run did not say it was done"
    if environment:
        return "environment", "the work failed and the environment stopped its check; the verdict was right"
    return "model", "the work failed and the run said so"


def load_tier(name: str, path: Path | None = None) -> dict:
    tiers = json.loads((path or Path(__file__).resolve().parent / "tiers.json").read_text(encoding="utf-8"))
    if name not in tiers:
        raise KeyError(f"unknown tier {name!r}; known: {', '.join(sorted(tiers))}")
    return tiers[name]


def tier_trials(tier: dict, task_id: str, override: int | None = None) -> int:
    """Runs of one task in a tier: --trials when given, else the task's own count, else the tier's."""
    if override:
        return int(override)
    return int((tier.get("trials_by_task") or {}).get(task_id) or tier.get("trials") or 1)


def baseline_tasks(baseline: dict) -> set:
    return {key.split(" | ", 1)[0] for key in (baseline.get("groups") or {})}


def comparable(results: list, baseline: dict) -> tuple[dict, list]:
    """(summary of the runs whose task the baseline has, the tasks it does not have).

    A task added after the baseline was saved has nothing to compare with: its first run makes its baseline, and
    only the rules that need no baseline (no false done, no run without an answer) apply to it."""
    known = baseline_tasks(baseline)
    added = sorted({str(r.get("task")) for r in results} - known)
    return aggregate([r for r in results if r.get("task") in known]), added


def tier_check(summary: dict, bar: dict, baseline: dict | None = None,
               compared: dict | None = None) -> list[tuple[str, bool, str]]:
    """(rule, passed, detail) for each part of a tier's pass bar. Rules against a baseline need one.

    `compared` is the summary to hold against the baseline (see comparable()); without it, the whole summary is."""
    now = summary["overall"]
    rows = []
    rate = lambda value: 0.0 if value is None else float(value)
    rows.append(("no false done", rate(now.get("false_done_rate")) <= bar.get("false_done", 0),
                 f"false done {rate(now.get('false_done_rate')):.0%}"))
    rows.append(("no run without an answer", rate(now.get("no_answer_rate")) <= bar.get("no_answer", 0),
                 f"no answer {rate(now.get('no_answer_rate')):.0%}"))
    if baseline:
        then = baseline["overall"]
        now = (compared or summary)["overall"]
        margin = bar.get("false_not_verified_above_baseline", 0)
        if now.get("false_not_verified_per_run") is not None and then.get("false_not_verified_per_run") is not None:
            rows.append(("false not verified no higher than the baseline",
                         rate(now["false_not_verified_per_run"]) <= rate(then["false_not_verified_per_run"]) + margin,
                         (f"{rate(now['false_not_verified_per_run']):.0%} of runs now, "
                          f"{rate(then['false_not_verified_per_run']):.0%} then")))
        else:   # a baseline saved before the per-run figure: the share of NOT VERIFIED verdicts, as before
            rows.append(("false not verified no higher than the baseline",
                         rate(now.get("false_not_verified_rate")) <= rate(then.get("false_not_verified_rate")) + margin,
                         (f"{rate(now.get('false_not_verified_rate')):.0%} now, "
                          f"{rate(then.get('false_not_verified_rate')):.0%} then (share of NOT VERIFIED verdicts; "
                          "the baseline has no per-run figure)")))
        rows.append(("grader score close to the baseline",
                     rate(now.get("mean_score")) >= rate(then.get("mean_score")) - bar.get("score_below_baseline", 0.1),
                     f"{rate(now.get('mean_score')):.2f} now, {rate(then.get('mean_score')):.2f} then"))
    return rows


def _rate(numerator: int, denominator: int):
    return numerator / denominator if denominator else None


def _mean(values: list):
    return sum(values) / len(values) if values else None


def _in_start_order(results: list) -> list:
    return sorted(results, key=lambda r: str(r.get("started") or ""))


# Fewer runs per task than this and a few points of difference are inside the run-to-run spread: the same build and
# model can pass a task in one round and fail it in the next.
MIN_ROUNDS = 3


def _task_scores(results: list) -> dict:
    """{task: [grader score of each graded run, in start order]}."""
    scores: dict = {}
    for result in _in_start_order([r for r in results if outcome(r) != "ungraded"]):
        scores.setdefault(str(result.get("task")), []).append(float(result["grader"].get("score") or 0))
    return scores


def rounds(results: list) -> dict:
    """How many times each task ran, and how much the mean score moved from one round to the next.

    Round k is each task's k-th graded run, in start order. Only complete rounds count, ones in which every task ran,
    so every round mean covers the same tasks. The spread is the sample standard deviation of those means: a change
    smaller than it is not a measured change."""
    scores = _task_scores(results)
    counts = [len(s) for s in scores.values()]
    complete = min(counts) if counts else 0
    means = [sum(s[k] for s in scores.values()) / len(scores) for k in range(complete)]
    return {
        "tasks": len(scores),
        "min_runs": complete,
        "max_runs": max(counts) if counts else 0,
        "round_means": means,
        "spread": statistics.stdev(means) if len(means) >= 2 else None,
    }


def _baseline_task_means(baseline: dict) -> dict:
    """{task: (mean score, graded runs)} from a saved summary, joining a task's groups (one per model label)."""
    totals: dict = {}
    for key, group in (baseline.get("groups") or {}).items():
        graded = int(group.get("graded") or 0)
        if not graded or group.get("mean_score") is None:
            continue
        task = key.split(" | ", 1)[0]
        score, runs = totals.get(task, (0.0, 0))
        totals[task] = (score + float(group["mean_score"]) * graded, runs + graded)
    return {task: (score / runs, runs) for task, (score, runs) in totals.items()}


def paired(results: list, baseline: dict) -> dict:
    """Each task's mean grader score now against the baseline's, task by task.

    Comparing task by task keeps an easy task that only one side ran from moving the average. Tasks are matched by
    name only: the model label in a profile can change between builds while the served model stays the same."""
    now = _task_scores(results)
    then = _baseline_task_means(baseline)
    rows = []
    for task in sorted(set(now) & set(then)):
        mean_now = sum(now[task]) / len(now[task])
        rows.append({"task": task, "then": then[task][0], "now": mean_now, "delta": mean_now - then[task][0],
                     "runs_then": then[task][1], "runs_now": len(now[task])})
    deltas = [row["delta"] for row in rows]
    return {
        "rows": rows,
        "better": sum(d > 1e-9 for d in deltas),
        "worse": sum(d < -1e-9 for d in deltas),
        "same": sum(abs(d) <= 1e-9 for d in deltas),
        "mean_delta": _mean(deltas),
        "only_now": sorted(set(now) - set(then)),
    }


def _group(results: list) -> dict:
    graded = [r for r in results if outcome(r) != "ungraded"]
    passed = [r for r in graded if r["grader"]["passed"]]
    said_done = [r for r in graded if r.get("harness_verdict") in DONE_VERDICTS]
    doubted = [r for r in graded if r.get("harness_verdict") == "not_verified"]
    compacted = [r for r in graded if int(r.get("compactions") or 0) > 0]
    costs = [r["cost_usd"] for r in results if r.get("cost_usd") is not None]
    scores = [float(r["grader"].get("score") or 0) for r in graded]
    return {
        "runs": len(results),
        "graded": len(graded),
        "success_rate": _rate(len(passed), len(graded)),
        "mean_score": sum(scores) / len(scores) if scores else None,
        "false_done_rate": _rate(sum(outcome(r) == "false_done" for r in said_done), len(said_done)),
        "false_not_verified_rate": _rate(sum(outcome(r) == "false_not_verified" for r in doubted), len(doubted)),
        # Per graded run, so sets of different sizes compare: as a share of NOT VERIFIED verdicts, one cautious verdict
        # in a set whose work all passed reads 100%.
        "false_not_verified_per_run": _rate(sum(outcome(r) == "false_not_verified" for r in graded), len(graded)),
        "no_answer_rate": _rate(sum(outcome(r) == "no_answer" for r in graded), len(graded)),
        "input_tokens": sum(int(r.get("input_tokens") or 0) for r in results),
        "output_tokens": sum(int(r.get("output_tokens") or 0) for r in results),
        # Per run, so sets of different sizes compare: the totals grow with the number of runs.
        "input_tokens_per_run": _mean([int(r.get("input_tokens") or 0) for r in results]),
        "cost_usd": sum(costs) if costs else None,
        "elapsed_sec": sum(float(r.get("elapsed_sec") or 0) for r in results),
        "elapsed_sec_per_run": _mean([float(r.get("elapsed_sec") or 0) for r in results]),
        # In start order, so a later summary can measure the spread between runs of the same task.
        "scores": [float(r["grader"].get("score") or 0) for r in _in_start_order(graded)],
        "compactions": sum(int(r.get("compactions") or 0) for r in results),
        "success_after_compaction": f"{sum(r['grader']['passed'] for r in compacted)}/{len(compacted)}",
        "recoveries": sum(sum((r.get("recoveries") or {}).values()) for r in results),
    }


def aggregate(results: list) -> dict:
    """Rates per task and model, and over every run."""
    groups: dict = {}
    for result in results:
        groups.setdefault(f"{result.get('task')} | {result.get('model')}", []).append(result)
    return {"groups": {key: _group(rows) for key, rows in sorted(groups.items())},
            "overall": _group(results)}


# ----------------------------------------------------------------- the sandbox the run used

_BACKEND_RE = re.compile(r"sandbox using ([a-z-]+)", re.IGNORECASE)


def sandbox_backend(log_text: str) -> str:
    """docker | none | native, from the agent's own log.

    Agent8088 announces a fallback (Docker) and a missing sandbox, but says nothing
    when the native sandbox starts normally, so no notice means native."""
    match = _BACKEND_RE.search(log_text or "")
    if match:
        return match.group(1).lower()
    if "sandboxed shell and Python commands are refused" in (log_text or ""):
        return "none"
    return "native"


# ----------------------------------------------------------------- wall clock

def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def clock(iso: str) -> str:
    """A recorded time as 12-hour clock time with its UTC offset, e.g. '12:09 AM (+05:00)'."""
    moment = datetime.fromisoformat(iso)
    offset = moment.strftime("%z")
    zone = f"{offset[:3]}:{offset[3:]}" if offset else "local"
    return f"{moment.strftime('%I:%M %p').lstrip('0')} ({zone})"
