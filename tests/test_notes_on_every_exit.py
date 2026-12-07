"""Every way a run can finish says what the run's own checks found.

Seen in real runs: a run ended by repeated output cut-offs, or by the repeated-call breaker, gave an honest model reply but
no verification level and no "NOT VERIFIED" headline, because only the ordinary finish path added the end-of-run notes."""
from types import SimpleNamespace as N
import pytest

from tests.test_completion_pipeline import _call, eng, failing_then_ok  # noqa: F401
from tests.test_length_retry import _PARTIAL_CALL, _length_response, _stop_response

PYTEST = _call("execute_shell", command="python -m pytest -q")
SAME = _call("execute_shell", command="echo same")
TESTED = {"mutation_count": 2, "verification": "verified", "passed_checks": 1}
REQUEST = [{"role": "user", "content": "run the echo command and report what it prints"}]
FAILED_RUN = "FAILED (failures=1)\nCommand exited with status 1."


def _stop(content):
    return N(choices=[N(message=N(content=content, tool_calls=None), finish_reason="stop")])


def test_a_run_ended_by_repeated_cutoffs_carries_the_headline(monkeypatch, eng):
    monkeypatch.setattr(eng, "LENGTH_CUTOFF_MAX_RETRIES", 4)
    monkeypatch.setattr(eng, "compact_messages", lambda *a, **k: False)
    monkeypatch.setattr(eng, "exec_tool", failing_then_ok([FAILED_RUN]))
    sent = []

    def fake(messages, tools, max_tokens=None, **kw):
        sent.append(tools)
        if tools == []:
            return _stop_response("partial work")
        return _stop_response(PYTEST) if len(sent) == 1 else _length_response(_PARTIAL_CALL)

    monkeypatch.setattr(eng, "_create_completion_with_fallback", fake)
    result = eng.run_agent(REQUEST, max_turns=10, allowed_tools={"execute_shell"})
    assert "main_llm_min_tokens" in result, result[:300]
    assert result.startswith("NOT VERIFIED:") and "partial work" in result


def test_a_run_ended_by_the_repeat_breaker_carries_the_headline(eng, monkeypatch):
    sent = []

    def scripted(messages, *_a, **_k):
        sent.append(str(messages[-1].get("content") or ""))
        reply = PYTEST if len(sent) == 1 else SAME if len(sent) <= 9 else "Gave up."
        return _stop(reply)

    monkeypatch.setattr(eng, "_create_completion_with_fallback", scripted)
    monkeypatch.setattr(eng, "exec_tool", failing_then_ok([FAILED_RUN]))
    answer = eng.run_agent(REQUEST, max_turns=30, tools_def=[], allowed_tools={"execute_shell"})
    assert "stopped because repeated tool calls made no progress" in answer, answer[:300]
    assert answer.startswith("NOT VERIFIED:")


def test_the_ordinary_finish_is_unchanged(eng, monkeypatch):
    monkeypatch.setattr(eng, "_create_completion_with_fallback",
                        lambda *a, **k: N(choices=[N(message=N(content="All done.", tool_calls=None),
                                                     finish_reason="stop")]))
    answer = eng.run_agent(REQUEST, max_turns=5, tools_def=[], allowed_tools=set())
    assert answer.startswith("All done.") and "NOT VERIFIED" not in answer


def test_tested_says_what_it_covers(engine):
    from agent8088.trajectory import TrajectoryState
    state = TrajectoryState({}, goal="g", message_count=1)
    state.data.update(TESTED)
    note = engine._with_task_notes("Done.", state)
    assert "the run's own tests" in note and "does not check the result against what was asked" in note


@pytest.mark.parametrize('level,failing,incomplete', [
    ('tested', False, False), ('exercised', False, False),
    ('unchecked', False, True), ('failed', True, True), ('tested', True, True),
])
def test_the_hard_backstop_uses_the_same_completion_policy(engine, monkeypatch, level, failing, incomplete):
    from agent8088.trajectory import TrajectoryState
    from tests.test_unmet_after_cap import _run, _calc
    monkeypatch.setattr(engine, 'DISPOSABLE_CONTAINER', True)
    monkeypatch.setattr(engine, 'MAX_POST_CHECK_ROUNDS', 2)
    # This is about the backstop's completion policy with every quiet round counted; the open-work gate, which holds the
    # cap off while a check is failing, has its own tests (test_post_check_open_work.py).
    monkeypatch.setattr(engine, 'POST_CHECK_GATE_OPEN_WORK', False)
    monkeypatch.setattr(TrajectoryState, 'assurance', lambda self: level)
    monkeypatch.setattr(TrajectoryState, 'check_failing', lambda self: failing)

    def script(i, messages):
        if 'no more tools will run' in str(messages[-1].get('content')):
            return 'Fresh summary.'
        return 'All done.' if i == 1 else _calc(i)

    _, _, trace = _run(engine, monkeypatch, 'compute', script)
    assert any(event['type'] == 'post_check_backstop' for event in trace)
    final = [event for event in trace if event['type'] == 'final_answer'][-1]
    assert final['incomplete'] is incomplete


@pytest.mark.parametrize('hard_backstop', [False, True])
@pytest.mark.parametrize('level', ['tested', 'exercised'])
def test_fresh_tests_do_not_excuse_an_explicitly_missing_deliverable(engine, monkeypatch, tmp_path, level, hard_backstop):
    from agent8088.trajectory import TrajectoryState
    from tests.test_unmet_after_cap import _run, _calc
    monkeypatch.setattr(engine, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(engine, 'ARTIFACTS_ROOT', tmp_path / 'artifacts')
    monkeypatch.setattr(engine, 'ALLOWED_PATHS', [tmp_path])
    monkeypatch.setattr(engine, 'DISPOSABLE_CONTAINER', True)
    monkeypatch.setattr(engine, 'MAX_POST_CHECK_ROUNDS', 2)
    monkeypatch.setattr(TrajectoryState, 'assurance', lambda self: level)
    def script(i, messages):
        marker = 'no more tools will run' if hard_backstop else 'Checks are complete'
        if marker in str(messages[-1].get('content')):
            return 'Finished.'
        return 'All done.' if i == 1 else _calc(i)
    answer, _, trace = _run(engine, monkeypatch, 'Compute and save the result to out.txt', script)
    assert 'out.txt' in answer and answer.startswith('NOT VERIFIED:')
    final = [event for event in trace if event['type'] == 'final_answer'][-1]
    assert final['incomplete'] is True
