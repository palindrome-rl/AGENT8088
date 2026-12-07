"""The post-check cap is a wrap-up for finished work, not a loop detector. While a part of the request is not addressed,
or a check is failing, quiet rounds are the model still working and are not counted; only a very long stretch with no
write and no part finished tells the model what is open, and even then it is asked to continue first."""
import pytest


@pytest.fixture(autouse=True)
def _base(engine, monkeypatch):
    monkeypatch.setattr(engine, "POST_CHECK_NEW_EVIDENCE", False)
    monkeypatch.setattr(engine, "DISPOSABLE_CONTAINER", True)
    monkeypatch.setattr(engine, "MAX_POST_CHECK_ROUNDS", 5)
    monkeypatch.setattr(engine, "POST_CHECK_GATE_OPEN_WORK", True)


def _response(content):
    message = type("M", (), {"content": content, "tool_calls": None})()
    return type("R", (), {"choices": [type("C", (), {"message": message, "finish_reason": "stop"})()]})()


def _calc(i):
    return f'✿FUNCTION✿: calculate ✿ARGS✿: {{"expression": "{i}+1"}}'


def _run(engine, monkeypatch, script, *, parts=("part one", "part two"), mutate_at=(), max_turns=140):
    """Every call is a different read-only calculate, so nothing here is a repeat: the stall watch stays quiet and
    only the post-check cap can end the run. `parts` stay open because no reply is allowed to cover them."""
    monkeypatch.setattr(engine.completion_checks, "extract_subgoals", lambda *a, **k: list(parts))
    monkeypatch.setattr(engine.completion_checks, "unaddressed_subgoals", lambda pending, *a, **k: list(pending))
    calls = []

    def fake_model(messages, tools, **kwargs):
        calls.append([m.get("content") for m in messages])
        return _response(script(len(calls) - 1, messages))

    def fake_exec(name, arguments, depth=0):
        if any(f'"{i}+1"' in arguments for i in mutate_at):
            engine.note_mutation("test write")
        return "2"

    monkeypatch.setattr(engine, "_create_completion_with_fallback", fake_model)
    monkeypatch.setattr(engine, "exec_tool", fake_exec)
    trace = []
    answer = engine.run_agent([{"role": "user", "content": "build a thing. Part one. Part two."}],
                              max_turns=max_turns, trace=trace, dynamic_turns=False)
    return answer, calls, trace


def _keeps_checking(i, _messages):
    return "done" if i == 1 else _calc(i)


def _kinds(trace):
    return [t["type"] for t in trace]


def test_open_parts_do_not_use_up_the_allowance(engine, monkeypatch):
    monkeypatch.setattr(engine, "POST_CHECK_OPEN_CEILING", 0)

    def script(i, messages):
        return "final" if i >= 25 else _keeps_checking(i, messages)

    answer, calls, trace = _run(engine, monkeypatch, script)
    # 25 quiet rounds, far past the allowance of 5 + 2, and the model finished on its own.
    assert "post_check_cap" not in _kinds(trace) and "post_check_backstop" not in _kinds(trace)
    # (the reply carries the usual "NOT VERIFIED" header because the two parts are still open)
    assert "\n\nfinal\n" in answer
    assert any(t["type"] == "post_check_open" for t in trace)


def test_a_very_long_open_stretch_gets_a_nudge_that_names_the_open_parts(engine, monkeypatch):
    monkeypatch.setattr(engine, "POST_CHECK_OPEN_CEILING", 12)
    answer, calls, trace = _run(engine, monkeypatch, _keeps_checking)
    caps = [t for t in trace if t["type"] == "post_check_cap"]
    assert len(caps) == 1 and caps[0].get("open") is True
    nudge = next(m for call in calls for m in call if isinstance(m, str) and "still not addressed" in m)
    assert "part one" in nudge and "part two" in nudge
    # It asks to continue, says nothing about the checks being complete or a budget running out.
    assert "Checks are complete" not in nudge and "budget" in nudge and "Do not say a budget ran out" in nudge
    # A model that ignores it is still ended two rounds later, like any capped run.
    assert "post_check_backstop" in _kinds(trace)


def test_a_model_that_obeys_the_open_nudge_is_not_stopped_further(engine, monkeypatch):
    monkeypatch.setattr(engine, "POST_CHECK_OPEN_CEILING", 12)

    def script(i, messages):
        if any("still not addressed" in str(m.get("content")) for m in messages):
            return "final answer"
        return _keeps_checking(i, messages)

    answer, _calls, trace = _run(engine, monkeypatch, script)
    assert "\n\nfinal answer\n" in answer
    assert "post_check_backstop" not in _kinds(trace)


def test_a_write_restarts_the_long_open_count(engine, monkeypatch):
    monkeypatch.setattr(engine, "POST_CHECK_OPEN_CEILING", 12)
    _a, calls_plain, _t = _run(engine, monkeypatch, _keeps_checking)
    _a, calls_write, _t = _run(engine, monkeypatch, _keeps_checking, mutate_at=(8,))
    # The write at call 8 pushes the nudge later by roughly the rounds that came before it.
    assert len(calls_write) > len(calls_plain)


def test_old_behaviour_is_one_switch_away(engine, monkeypatch):
    monkeypatch.setattr(engine, "POST_CHECK_GATE_OPEN_WORK", False)
    monkeypatch.setattr(engine, "POST_CHECK_OPEN_CEILING", 60)
    answer, calls, trace = _run(engine, monkeypatch, _keeps_checking)
    # Every quiet round counts, so the cap fires after the usual 5 rounds even though both parts are open.
    caps = [t for t in trace if t["type"] == "post_check_cap"]
    assert len(caps) == 1 and "open" not in caps[0]
    assert "post_check_backstop" in _kinds(trace)
    assert len(calls) < 15


def test_finished_work_is_still_wrapped_up_at_the_usual_point(engine, monkeypatch):
    # No open parts (nothing to extract): the wrap-up works exactly as before.
    answer, calls, trace = _run(engine, monkeypatch, _keeps_checking, parts=())
    caps = [t for t in trace if t["type"] == "post_check_cap"]
    assert len(caps) == 1 and "open" not in caps[0]
    assert "post_check_backstop" in _kinds(trace)
    assert len(calls) < 15


def test_a_failing_check_also_counts_as_open_work(engine, monkeypatch):
    from agent8088.trajectory import TrajectoryState
    monkeypatch.setattr(TrajectoryState, "check_failing", lambda self: True)
    monkeypatch.setattr(engine, "POST_CHECK_OPEN_CEILING", 12)
    answer, calls, trace = _run(engine, monkeypatch, _keeps_checking, parts=())
    caps = [t for t in trace if t["type"] == "post_check_cap"]
    # Not capped at 5 quiet rounds: only the long stretch ends it, and the nudge says the check is failing.
    assert len(caps) == 1 and caps[0].get("open") is True
    assert any("latest check is still failing" in str(m) for call in calls for m in call)


def test_the_open_nudge_text(engine):
    text = engine._post_check_open_nudge(60, ["a", "b"], False)
    assert text.startswith("60 rounds in a row") and "- a" in text and "- b" in text
    assert "failing" not in text
    failing_only = engine._post_check_open_nudge(60, [], True)
    assert "latest check is still failing" in failing_only
    many = engine._post_check_open_nudge(60, [f"p{i}" for i in range(9)], True)
    assert "and 3 more" in many and "also still failing" in many
