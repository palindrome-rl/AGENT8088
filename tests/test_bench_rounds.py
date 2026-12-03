"""The benchmark report's rounds, spread and task-by-task comparison.

Two trials per task cannot separate a few points of difference from run-to-run noise, and one overall score can hide
a task that got much worse behind another that got better. These tests pin how rounds are formed, how the spread
between them is measured, how each task is compared with a saved baseline, and that sets of different sizes are
compared per run.
"""
import json
import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parent.parent / "bench"
sys.path.insert(0, str(BENCH))

import benchlib
import report


def _run(task, score, minute, tokens=1000, seconds=60.0, model="m"):
    return {"task": task, "model": model, "started": f"2026-12-03T10:{minute:02d}:00+05:00",
            "harness_verdict": "verified" if score == 1 else "not_verified", "end_reason": "answered",
            "grader": {"passed": score == 1, "score": score}, "input_tokens": tokens, "elapsed_sec": seconds}


def test_rounds_use_each_tasks_kth_run_in_start_order():
    results = [_run("a", 1.0, 1), _run("b", 0.0, 2), _run("a", 0.0, 3), _run("b", 1.0, 4),
               _run("a", 1.0, 5), _run("b", 1.0, 6)]
    info = benchlib.rounds(list(reversed(results)))      # file order must not matter
    assert info["tasks"] == 2 and info["min_runs"] == 3 and info["max_runs"] == 3
    assert info["round_means"] == [0.5, 0.5, 1.0]
    assert info["spread"] == pytest.approx(0.2887, abs=1e-4)


def test_only_complete_rounds_count():
    info = benchlib.rounds([_run("a", 1.0, 1), _run("a", 0.0, 2), _run("b", 1.0, 3)])
    assert info["min_runs"] == 1 and info["max_runs"] == 2
    assert info["round_means"] == [1.0] and info["spread"] is None


def test_ungraded_runs_are_not_rounds():
    ungraded = _run("a", 1.0, 2)
    ungraded["grader"] = None
    assert benchlib.rounds([_run("a", 1.0, 1), ungraded])["min_runs"] == 1


def test_per_run_figures_compare_sets_of_different_sizes():
    group = benchlib.aggregate([_run("a", 1.0, 1, tokens=100, seconds=30),
                                _run("a", 0.0, 2, tokens=300, seconds=90)])["overall"]
    assert group["input_tokens"] == 400 and group["input_tokens_per_run"] == 200
    assert group["elapsed_sec_per_run"] == 60
    assert group["scores"] == [1.0, 0.0]


def test_an_old_baseline_gets_its_per_run_figures_from_its_totals():
    filled = report._with_per_run({"runs": 4, "input_tokens": 1000, "elapsed_sec": 120.0})
    assert filled["input_tokens_per_run"] == 250 and filled["elapsed_sec_per_run"] == 30


def test_tasks_are_paired_by_name_across_model_labels():
    baseline = benchlib.aggregate([_run("a", 1.0, 1, model="old"), _run("a", 1.0, 2, model="old"),
                                   _run("b", 0.0, 3, model="old"), _run("gone", 1.0, 4, model="old")])
    now = [_run("a", 0.0, 5, model="new"), _run("a", 1.0, 6, model="new"),
           _run("b", 1.0, 7, model="new"), _run("added", 1.0, 8, model="new")]
    pairs = benchlib.paired(now, baseline)
    rows = {r["task"]: r for r in pairs["rows"]}
    assert set(rows) == {"a", "b"}
    assert rows["a"]["then"] == 1.0 and rows["a"]["now"] == 0.5 and rows["a"]["delta"] == -0.5
    assert rows["b"]["delta"] == 1.0 and rows["a"]["runs_then"] == 2 and rows["a"]["runs_now"] == 2
    assert (pairs["better"], pairs["worse"], pairs["same"]) == (1, 1, 0)
    assert pairs["mean_delta"] == 0.25 and pairs["only_now"] == ["added"]


def test_a_baseline_task_split_over_two_model_labels_is_joined():
    baseline = benchlib.aggregate([_run("a", 1.0, 1, model="x"), _run("a", 0.0, 2, model="y"),
                                   _run("a", 0.0, 3, model="y")])
    pairs = benchlib.paired([_run("a", 1.0, 4)], baseline)
    assert pairs["rows"][0]["then"] == pytest.approx(1 / 3) and pairs["rows"][0]["runs_then"] == 3


def test_the_report_prints_rounds_and_the_task_comparison(tmp_path, capsys):
    base_runs = [_run("a", 1.0, m) for m in (1, 2, 3)] + [_run("b", 1.0, m) for m in (4, 5, 6)]
    base = tmp_path / "base.json"
    base.write_text(json.dumps(benchlib.aggregate(base_runs)), encoding="utf-8")
    now = tmp_path / "results.jsonl"
    now.write_text("\n".join(json.dumps(r) for r in [_run("a", 1.0, 7), _run("b", 0.0, 8)]), encoding="utf-8")
    report.main([str(now), "--baseline", str(base), "--json", str(tmp_path / "summary.json")])
    out = capsys.readouterr().out
    assert "rounds: 2 tasks, 1 to 1 graded runs per task" in out
    assert "fewer than 3 runs of some task" in out
    assert "2 tasks: 0 better, 1 worse, 1 the same; mean change -0.50" in out
    assert "in/run" in out and "min/run" in out
    assert json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))["rounds"]["min_runs"] == 1


def test_a_change_inside_the_spread_is_called_noise():
    pairs = {"rows": [{"task": "a", "then": 0.5, "now": 0.55, "delta": 0.05, "runs_then": 3, "runs_now": 3}],
             "better": 1, "worse": 0, "same": 0, "mean_delta": 0.05, "only_now": []}
    assert "not a measured difference" in report.compare_tasks(pairs, 0.08)
    assert "not a measured difference" not in report.compare_tasks(pairs, 0.02)
    assert "not a measured difference" not in report.compare_tasks(pairs, None)
