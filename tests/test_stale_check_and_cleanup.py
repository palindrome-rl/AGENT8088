"""Two verdict misreads seen in test runs.

1. A failed check outlived a later pass of the same check. `python test_jqlite.py | grep -A3 '^FAIL'` failed before the
   fixes. Later runs of `python test_jqlite.py | tail -25` printed only passes, but the verdict kept "the latest check
   failed" because the command text after the pipe differed.
2. Tidying up counted as a change. `rm -rf _chk` or `rm -f artifacts/.deploycheck_*.sh` after the last passing test
   made the verdict "nothing was run or tested after the last change", in all four shell tasks of one round.
"""
import pytest

from agent8088 import completion
from agent8088.trajectory import TrajectoryState, _output_reports_pass, _same_check_filtered


def _state():
    return TrajectoryState({}, goal="g", message_count=1)


def _run(state, command, result, verdict="unknown", mutated=False):
    operation = state.before_tool("execute_shell")
    state.after_tool(operation, result, failed=False, blocked=False, mutated=mutated, verdict=verdict,
                     command=command)


FAILED = "FAIL: filter .a[] gave 1\nFAIL: slice\n2 tests failed\nCommand exited with status 1."


def test_the_same_check_through_another_filter_settles_the_failure():
    state = _state()
    _run(state, "python test_jqlite.py | grep -A3 '^FAIL'", FAILED, verdict="failed")
    assert state.check_failing()
    _run(state, "python test_jqlite.py | tail -25", "ok 61\nok 62\nok 63\nok 64\nok 65\n65/65 passed")
    assert not state.check_failing()


@pytest.mark.parametrize("output", [
    "ok 64\nok 65",                                    # no summary: says nothing about the earlier tests
    "63 passed, 2 failed",                             # still failing
    "",                                                # filtered to nothing
    "65/65 passed\nTraceback (most recent call last):\n  File x",
    "0 tests ran",
])
def test_a_rerun_without_a_clear_pass_keeps_the_failure(output):
    state = _state()
    _run(state, "python test_jqlite.py | grep -A3 '^FAIL'", FAILED, verdict="failed")
    _run(state, "python test_jqlite.py | tail -25", output)
    assert state.check_failing()


def test_a_different_check_does_not_settle_it():
    state = _state()
    _run(state, "python test_jqlite.py | grep -A3 '^FAIL'", FAILED, verdict="failed")
    _run(state, "python test_other.py | tail -5", "5 passed")
    assert state.check_failing()


@pytest.mark.parametrize("failed,rerun,same", [
    ("python test_x.py | grep FAIL", "python test_x.py | tail -25", True),
    ("python test_x.py 2>&1 | head -40", "python test_x.py", True),
    ("python test_x.py | tail -5", "python test_x.py | python fix.py", False),
    ("python test_x.py | tail", "python test_y.py | tail", False),
    ("python test_x.py && rm x | tail", "python test_x.py | tail", False),
    ("python test_x.py", "python test_x.py", False),   # no filter: the exact-command rule handles it
])
def test_same_check_through_filters(failed, rerun, same):
    assert _same_check_filtered(failed, rerun) is same


@pytest.mark.parametrize("output,passed", [
    ("65 passed in 0.4s", True),
    ("Ran 12 tests in 0.01s\n\nOK", True),
    ("19/19 passed", True),
    ("all tests passed", True),
    ("12 passed, 0 failed", True),
    ("12 passed, 1 failed", False),
    ("12 passed, 1 skipped", False),
    ("done", False),
])
def test_what_counts_as_a_clear_pass(output, passed):
    assert _output_reports_pass(output) is passed


# --- cleanup --------------------------------------------------------------------------------------------------------

@pytest.fixture
def ws(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    (tmp_path / "backup.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_given.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (tmp_path / "check_config.txt").write_text("keep me\n", encoding="utf-8")
    state = _state()
    state.start_files = completion.inventory([tmp_path])
    return engine, state, tmp_path


@pytest.mark.parametrize("command", [
    "rm -rf _chk",
    "rm -f artifacts/.deploycheck_*.sh && rm -rf .deploytest*",
    "cd artifacts && rm -rf tmp_out",
    "Remove-Item -Recurse -Force _scratch",
])
def test_removing_the_runs_own_scratch_is_not_a_change(ws, command):
    engine, state, _ = ws
    assert engine._removes_only_run_scratch("execute_shell", {"command": command}, "", state)


@pytest.mark.parametrize("command", [
    "rm backup.sh",                       # a deliverable, not scratch
    "rm -rf tests",                       # held files the request started with
    "rm tests/test_given.py",             # a given test
    "rm check_config.txt",                # scratch-like name, but it was there at the start
    "rm -rf _chk && echo done",           # something else runs too
    "rm -rf _chk | tee log",
    "rm -rf ../_chk",
    "rm -rf tests/*",
])
def test_other_removals_still_count(ws, command):
    engine, state, _ = ws
    assert not engine._removes_only_run_scratch("execute_shell", {"command": command}, "", state)


def test_without_a_start_inventory_nothing_is_excused(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    state = _state()
    assert not engine._removes_only_run_scratch("execute_shell", {"command": "rm -rf _chk"}, "", state)


def test_a_failed_removal_is_not_excused(ws):
    engine, state, _ = ws
    assert not engine._removes_only_run_scratch(
        "execute_shell", {"command": "rm -rf _chk"}, "rm: cannot remove\nCommand exited with status 1.", state)
