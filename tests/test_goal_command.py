"""/goal keeps working round after round until the harness's own verdict says the goal is met.

Asked for: "/goal should cause the system to keep going until the goal is achieved, even if there is an error along
the way." The harness verdict decides, never the model's claim. A provider error waits and carries on. ESC, a round
limit, a time limit, the same problem three rounds in a row, or a check that cannot run here stops it.
"""

import io

import pytest
from rich.console import Console

from agent8088 import cli


@pytest.fixture
def out(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, force_terminal=False, width=200))
    return buf


@pytest.fixture
def session(monkeypatch):
    fresh = cli.Session()
    monkeypatch.setattr(cli, "S", fresh)
    return fresh


def _rounds(monkeypatch, session, results):
    """Fake rounds: each item is (answer, end_reason). Returns the messages each round was sent."""
    sent = []
    results = list(results)

    def fake_do_chat(message):
        sent.append(message)
        answer, end = results.pop(0)
        session.last_trace = [{"type": "model_error"}] if end == "model_error" else (
            [{"type": "final_answer", "incomplete": end == "checks_failed"}] if end in ("answered", "checks_failed")
            else [{"type": "max_turns"}] if end == "turn_limit" else [])
        if end == "interrupted":
            session.conversation_trace = [{"interrupted": True}]
        return answer

    monkeypatch.setattr(cli, "do_chat", fake_do_chat)
    waits = []
    monkeypatch.setattr(cli, "_goal_wait", lambda seconds: waits.append(seconds) or False)
    return sent, waits


VERIFIED = "Built it.\n\nVerdict: VERIFIED (a test run passed after the last change)."
NOT_VERIFIED = "NOT VERIFIED: the latest check failed (pytest -q). Details are in the notes at the end.\n\nI tried."


def test_it_stops_as_soon_as_the_harness_says_verified(monkeypatch, out, session):
    sent, _ = _rounds(monkeypatch, session, [(VERIFIED, "answered")])
    assert cli.run_goal("the tests pass").startswith("goal reached after 1 round")
    assert len(sent) == 1 and "Goal: the tests pass" in sent[0]


def test_a_not_verified_round_is_followed_by_one_that_starts_from_the_finding(monkeypatch, out, session):
    sent, _ = _rounds(monkeypatch, session, [(NOT_VERIFIED, "checks_failed"), (VERIFIED, "answered")])
    assert cli.run_goal("the tests pass").startswith("goal reached after 2 rounds")
    assert "the latest check failed (pytest -q)" in sent[1]
    assert "do not start over" in sent[1] and "Goal: the tests pass" in sent[1]


def test_a_model_claim_without_a_verdict_does_not_end_a_round_that_hit_its_limit(monkeypatch, out, session):
    sent, _ = _rounds(monkeypatch, session, [("All done, everything works!", "turn_limit"), (VERIFIED, "answered")])
    cli.run_goal("x")
    assert len(sent) == 2 and "turn limit" in sent[1]


def test_a_provider_error_waits_and_carries_on(monkeypatch, out, session):
    sent, waits = _rounds(monkeypatch, session, [("I could not answer: 504", "model_error"),
                                                  ("I could not answer: 504", "model_error"),
                                                  (VERIFIED, "answered")])
    assert cli.run_goal("x").startswith("goal reached after 3 rounds")
    assert waits == [30, 60]
    assert "provider error" in sent[1] and "Do not start over" in sent[1]


def test_too_many_provider_errors_stop_it(monkeypatch, out, session):
    monkeypatch.setattr(cli, "GOAL_MAX_PROVIDER_ERRORS", 2)
    _rounds(monkeypatch, session, [("e", "model_error")] * 3)
    assert "provider failed 3 rounds in a row" in cli.run_goal("x")


def test_esc_during_the_wait_stops_it(monkeypatch, out, session):
    _rounds(monkeypatch, session, [("e", "model_error")])
    monkeypatch.setattr(cli, "_goal_wait", lambda seconds: True)
    assert cli.run_goal("x") == "goal stopped with ESC"


def test_esc_during_a_round_stops_it(monkeypatch, out, session):
    _rounds(monkeypatch, session, [(None, "interrupted")])
    assert cli.run_goal("x") == "goal stopped: stopped with ESC"


def test_the_same_problem_three_rounds_in_a_row_stops_it(monkeypatch, out, session):
    sent, _ = _rounds(monkeypatch, session, [(NOT_VERIFIED, "checks_failed")] * 5)
    assert "same problem came back 3 rounds in a row" in cli.run_goal("x")
    assert len(sent) == 3


def test_the_round_limit_stops_it(monkeypatch, out, session):
    monkeypatch.setattr(cli, "GOAL_MAX_ROUNDS", 2)
    _rounds(monkeypatch, session, [("NOT VERIFIED: a. x", "checks_failed"), ("NOT VERIFIED: b. x", "checks_failed")])
    assert "not reached after 2 rounds" in cli.run_goal("x")


def test_could_not_verify_stops_and_says_why(monkeypatch, out, session):
    _rounds(monkeypatch, session, [("Done.\n\nVerdict: COULD NOT VERIFY (the sandbox blocked the test run).",
                                    "answered")])
    assert "could not run on this machine" in cli.run_goal("x")


def test_partly_verified_carries_on(monkeypatch, out, session):
    sent, _ = _rounds(monkeypatch, session, [
        ("Done.\n\nVerdict: PARTLY VERIFIED (exercised, no test run passed).", "answered"), (VERIFIED, "answered")])
    cli.run_goal("x")
    assert "only partly verified: exercised, no test run passed" in sent[1]


def test_an_answer_that_changed_nothing_and_failed_nothing_is_done(monkeypatch, out, session):
    _rounds(monkeypatch, session, [("The capital is Paris.", "answered")])
    assert cli.run_goal("find the capital").startswith("goal reached after 1 round")


def test_end_reason_recording_is_restored(monkeypatch, out, session):
    _rounds(monkeypatch, session, [(VERIFIED, "answered")])
    session.record_end_reason = False
    cli.run_goal("x")
    assert session.record_end_reason is False


def test_goal_needs_text_and_is_registered(out, session):
    cli.cmd_goal("")
    assert "usage: /goal" in out.getvalue()
    assert "goal" in cli.COMMANDS and "goal" in cli.COMMAND_DETAILS
    assert "goal" in {spec[0] for spec in cli.COMMAND_SPECS}


def test_goal_is_refused_on_hold(monkeypatch, out, session):
    session.hold = True
    monkeypatch.setattr(cli, "run_goal", lambda goal: pytest.fail("must not run on hold"))
    cli.cmd_goal("x")
    assert "on hold" in out.getvalue()


class _Esc:
    _active = False

    def __init__(self):
        import threading
        self.triggered = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def paused(self):
        from contextlib import nullcontext
        return nullcontext()


def test_goal_through_the_real_chat_turn(monkeypatch, out, session):
    """do_chat returns the run's answer and records the end reason, so the verdict is read for real."""
    for name in ("_ensure_autosave_session", "_report_pending_capture", "_save_session_safely",
                 "_after_turn_plan_state"):
        monkeypatch.setattr(cli, name, lambda *a, **k: None)
    monkeypatch.setattr(cli, "_await_memory_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "EscListener", _Esc)
    answers = iter([NOT_VERIFIED, VERIFIED])
    seen = []

    def run_agent(messages, *, trace=None, **kwargs):
        seen.append(messages[-1]["content"])
        answer = next(answers)
        if trace is not None:
            trace.append({"type": "final_answer", "content": answer, "incomplete": answer.startswith("NOT")})
        messages.append({"role": "assistant", "content": answer})
        return answer

    monkeypatch.setattr(cli.A, "run_agent", run_agent)
    assert cli.run_goal("the tests pass").startswith("goal reached after 2 rounds")
    assert "the latest check failed (pytest -q)" in seen[1]
