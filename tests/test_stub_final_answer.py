"""A forced ending must not hand the user a heading with nothing under it.

When a run is stopped (the post-check backstop, the turn budget, /finish) the model gets one last call with no tools to
report its work. A model that spends that call on a lead-in ("Final answer below.") and then stops left the user with
one line and no account of what was done, what was checked and what is still broken. These pin the detector and the
one retry (thinking reduced, a fixed structure to fill in) that follows a stub, and that a second stub is not passed
off as an answer.
"""
import pytest

from agent8088 import completion as c


@pytest.mark.parametrize("text", [
    "", "   ", "\n", "Final answer below.", "Final answer below", "**Final answer:**", "## Final answer",
    "Here is my final answer:", "Here's the summary:", "Summary below.", "My final answer follows.",
    "Final summary", "The complete report is below:", "Answer:", "Final answer below.\n\n",
])
def test_a_lead_in_with_nothing_under_it_is_a_stub(text):
    assert c.is_stub_answer(text)


@pytest.mark.parametrize("text", [
    "Done. The game is in index.html.",
    "Final answer: the file is saved as out.csv with 120 rows.",
    "Final answer below.\n\n- index.html written\n- the smoke test passed",
    "The build works, but two checks still fail: the login form and the map zoom.",
    "I could not finish: the API key was rejected.",
    "42",
    "Stopped after repeated checks with no further changes.",
])
def test_a_real_answer_is_not_a_stub(text):
    assert not c.is_stub_answer(text)


def test_a_long_reply_is_never_a_stub():
    assert not c.is_stub_answer("Final answer below. " + "x " * 200)


# --- the one last call -------------------------------------------------------------------------------------------------


def _response(text):
    message = type("M", (), {"content": text, "tool_calls": None})()
    return type("R", (), {"choices": [type("C", (), {"message": message, "finish_reason": "stop"})()],
                          "usage": None})()


class _Calls:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, messages, tools, **kw):
        self.calls.append({"messages": messages, "tools": tools, **kw})
        return _response(self.replies.pop(0))


def _ask(engine, monkeypatch, replies, **extra):
    fake = _Calls(replies)
    monkeypatch.setattr(engine, "_create_completion_with_fallback", fake)
    answer = engine._answer_from_context(
        [{"role": "user", "content": "build it"}], system_prompt="", temperature=0.1, budget=None, on_token=None,
        interrupt_check=lambda: False, trace=None, turn=3, client=None, provider_name=None, model_name=None, **extra)
    return answer, fake


def test_a_real_answer_costs_one_call(engine, monkeypatch):
    answer, fake = _ask(engine, monkeypatch, ["Built index.html; the smoke test passes."])
    assert answer == "Built index.html; the smoke test passes." and len(fake.calls) == 1


def test_a_stub_gets_one_more_call_with_thinking_reduced_and_a_structure(engine, monkeypatch):
    answer, fake = _ask(engine, monkeypatch, ["Final answer below.", "Done: index.html. Not verified: the zoom."])
    assert answer == "Done: index.html. Not verified: the zoom."
    assert len(fake.calls) == 2
    retry = fake.calls[1]
    assert retry["thinking"] == "length_retry" and retry["tools"] == []
    last = retry["messages"][-1]["content"]
    assert "what is done" in last.lower() and "not done" in last.lower()
    # The stub itself is in the conversation the retry sees, so the model can see what it did.
    assert any(m.get("content") == "Final answer below." for m in retry["messages"])


def test_a_second_stub_is_not_passed_off_as_an_answer(engine, monkeypatch):
    answer, fake = _ask(engine, monkeypatch, ["Final answer below.", "Summary:"])
    assert answer is None and len(fake.calls) == 2


def test_an_empty_first_reply_is_still_none_after_one_retry(engine, monkeypatch):
    answer, fake = _ask(engine, monkeypatch, ["", ""])
    assert answer is None and len(fake.calls) == 2


def test_the_retry_failing_leaves_no_stub_behind(engine, monkeypatch):
    replies = iter(["Final answer below."])

    def fake(messages, tools, **kw):
        try:
            return _response(next(replies))
        except StopIteration:
            raise RuntimeError("provider down")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", fake)
    answer = engine._answer_from_context(
        [{"role": "user", "content": "x"}], system_prompt="", temperature=0.1, budget=None, on_token=None,
        interrupt_check=lambda: False, trace=None, turn=1, client=None, provider_name=None, model_name=None)
    assert answer is None


def test_a_stub_is_recorded_in_the_trace(engine, monkeypatch):
    trace = []
    fake = _Calls(["Final answer below.", "Done: index.html."])
    monkeypatch.setattr(engine, "_create_completion_with_fallback", fake)
    engine._answer_from_context(
        [{"role": "user", "content": "x"}], system_prompt="", temperature=0.1, budget=None, on_token=None,
        interrupt_check=lambda: False, trace=trace, turn=7, client=None, provider_name=None, model_name=None)
    assert any(e.get("type") == "stub_answer" and e.get("turn") == 7 for e in trace)
