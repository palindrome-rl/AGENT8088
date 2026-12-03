"""Compaction keeps what the checks established, word for word.

A model-written summary keeps few of the details a long run keeps needing afterwards: which check is failing and
how, which fixes already missed, and how the work was last shown to pass. The controller knows these exactly, so
the harness record appended to every summary now carries them, rebuilt fresh at each compaction.
"""
from types import SimpleNamespace as N

import pytest

from agent8088.trajectory import TrajectoryState

FAIL = "FAILED tests/test_calc.py::test_add - assert 3 == 2\n1 failed in 0.11s\nCommand exited with status 1."
OTHER = "E   ModuleNotFoundError: No module named 'pricing'\nCommand exited with status 1."
PASS = "2 passed in 0.10s"


@pytest.fixture
def state(tmp_path):
    return TrajectoryState({}, goal="fix the calculator", message_count=1, workspace=str(tmp_path))


def _edit(s, tmp_path):
    op = s.before_tool("edit_file")
    s.after_tool(op, "ok", failed=False, blocked=False, mutated=True, path=str(tmp_path / "calc.py"))


def _run(s, result, verdict, command="python -m pytest -q"):
    op = s.before_tool("execute_shell")
    s.after_tool(op, result, failed=verdict == "failed", blocked=False, mutated=False, verdict=verdict,
                 command=command)


def test_nothing_to_say_before_any_check(state):
    assert state.compaction_facts() == []


def test_a_failing_check_is_named_with_its_error(state):
    _run(state, FAIL, "failed")
    facts = state.compaction_facts()
    assert len(facts) == 1
    assert facts[0].startswith("Check failing now: python -m pytest -q -> ")
    assert "assert 3 == 2" in facts[0] or "1 failed" in facts[0]


def test_a_fix_that_missed_is_said(state, tmp_path):
    _run(state, FAIL, "failed")
    _edit(state, tmp_path)
    _run(state, FAIL, "failed")
    _edit(state, tmp_path)
    _run(state, FAIL, "failed")
    facts = state.compaction_facts()
    assert any("failed the same way after a change 2 times" in line for line in facts)
    # The failing check is described once, not again as an earlier miss.
    assert not any(line.startswith("Earlier fixes missed") for line in facts)


def test_an_earlier_miss_stays_after_the_failure_changes(state, tmp_path):
    _run(state, FAIL, "failed")
    _edit(state, tmp_path)
    _run(state, FAIL, "failed")
    _edit(state, tmp_path)
    _run(state, OTHER, "failed", command="python -m pytest -q tests/test_pricing.py")
    facts = state.compaction_facts()
    assert facts[0].startswith("Check failing now: python -m pytest -q tests/test_pricing.py")
    missed = [line for line in facts if line.startswith("Earlier fixes missed: python -m pytest -q")]
    assert missed and missed[0].endswith("(same failure after 2 attempts)")


def test_the_last_passing_check_is_kept_and_the_failure_cleared(state, tmp_path):
    _run(state, FAIL, "failed")
    _edit(state, tmp_path)
    _run(state, PASS, "passed")
    facts = state.compaction_facts()
    assert "Last check that passed: python -m pytest -q" in facts
    assert not any(line.startswith("Check failing now") for line in facts)


def test_the_facts_stay_short(state, tmp_path):
    long_command = "python -m pytest -q " + "tests/test_" + "x" * 400 + ".py"
    _run(state, "E   " + "y" * 900 + "\nCommand exited with status 1.", "failed", command=long_command)
    _run(state, PASS, "passed", command=long_command + " -k fast")
    assert all(len(line) <= 320 for line in state.compaction_facts())


# ---------------------------------------------------------------- in the summary itself

def _response(content):
    return N(choices=[N(message=N(content=content, tool_calls=None), finish_reason="stop")])


@pytest.fixture
def summarizer(engine, monkeypatch):
    replies = iter(["FIRST SUMMARY", "SECOND SUMMARY", "THIRD SUMMARY"])
    monkeypatch.setattr(engine, "create_completion", lambda *a, **k: _response(next(replies)))
    monkeypatch.setattr(engine, "_TURN_FILES_TOUCHED", [])
    monkeypatch.setattr(engine, "_VERDICT_LEDGER", {})
    return engine


def _msgs(prefix, count):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"{prefix} {i}"} for i in range(count)]


def test_the_summary_record_carries_the_facts(summarizer, state):
    _run(state, FAIL, "failed")
    messages = _msgs("early", 8)
    assert summarizer.compact_messages(messages, keep=3, completion_client=object(), run_trajectory=state)
    summary = messages[0]["content"]
    assert summarizer._HARNESS_RECORD_HEADING in summary
    assert "Check failing now: python -m pytest -q" in summary.split(summarizer._HARNESS_RECORD_HEADING)[1]


def test_the_record_is_rebuilt_not_stacked(summarizer, state, tmp_path):
    _run(state, FAIL, "failed")
    messages = _msgs("early", 8)
    summarizer.compact_messages(messages, keep=3, completion_client=object(), run_trajectory=state)
    _edit(state, tmp_path)
    _run(state, PASS, "passed")
    messages.extend(_msgs("later", 8))
    summarizer.compact_messages(messages, keep=3, completion_client=object(), run_trajectory=state)
    summary = messages[0]["content"]
    assert summary.count(summarizer._HARNESS_RECORD_HEADING) == 1
    assert "Check failing now" not in summary
    assert "Last check that passed: python -m pytest -q" in summary


def test_without_a_trajectory_the_record_is_as_before(summarizer):
    messages = _msgs("early", 8)
    summarizer.compact_messages(messages, keep=3, completion_client=object())
    assert messages[0]["content"] == "Conversation summary:\nFIRST SUMMARY"


def test_a_broken_trajectory_never_stops_compaction(summarizer):
    broken = N(compaction_facts=lambda: 1 / 0)
    messages = _msgs("early", 8)
    assert summarizer.compact_messages(messages, keep=3, completion_client=object(), run_trajectory=broken)
    assert messages[0]["content"].startswith("Conversation summary:\nFIRST SUMMARY")
