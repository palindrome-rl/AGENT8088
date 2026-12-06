"""A bare "continue" carries on with the task unless the session is on hold.

Seen in use: a run ended on a provider error, the user typed "continue", and the REPL answered "not on hold": the single
word matched the /continue command, which only releases a /hold, so the agent never saw the request. On hold, the word
still releases the hold as before. After a temporary provider failure the answer now says the work is kept and that
"continue" carries on.
"""

import io
import threading
from contextlib import nullcontext

import pytest
from rich.console import Console

from agent8088 import cli
from agent8088 import engine as A


@pytest.fixture
def out(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, force_terminal=False, width=200))
    return buf


@pytest.fixture
def session(monkeypatch):
    fresh = cli.Session()
    monkeypatch.setattr(cli, "S", fresh)
    monkeypatch.setattr(cli, "_ensure_autosave_session", lambda query: None)
    monkeypatch.setattr(cli, "_report_pending_capture", lambda: None)
    monkeypatch.setattr(cli, "_save_session_safely", lambda: None)
    return fresh


class _Esc:
    _active = False

    def __init__(self):
        self.triggered = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def paused(self):
        return nullcontext()


@pytest.fixture
def calls(monkeypatch):
    seen = {"run_agent": [], "reply": []}

    def run_agent(messages, **kwargs):
        seen["run_agent"].append(messages[-1]["content"] if messages else "")
        return "worked"

    def reply_without_tools(messages, *, kind, **kwargs):
        seen["reply"].append(kind)
        messages.append({"role": "assistant", "content": "on hold reply"})
        return "on hold reply"

    monkeypatch.setattr(cli, "EscListener", _Esc)
    monkeypatch.setattr(cli.A, "run_agent", run_agent)
    monkeypatch.setattr(cli.A, "reply_without_tools", reply_without_tools)
    monkeypatch.setattr(cli, "_await_memory_capture", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_after_turn_plan_state", lambda: None)
    return seen


def _type(monkeypatch, *typed):
    lines = iter([*typed, "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda: next(lines))
    cli._repl_turns()


@pytest.mark.parametrize("word", ["continue", "Continue", "CONTINUE"])
def test_bare_continue_with_nothing_on_hold_goes_to_the_agent(monkeypatch, out, session, calls, word):
    _type(monkeypatch, word)
    assert len(calls["run_agent"]) == 1
    assert "not on hold" not in out.getvalue()


def test_bare_continue_on_hold_still_releases_the_hold(monkeypatch, out, session, calls):
    session.hold = True
    _type(monkeypatch, "continue")
    assert session.hold is False
    assert calls["run_agent"] == []
    assert "resumed" in out.getvalue()


def test_slash_continue_is_unchanged(monkeypatch, out, session, calls):
    _type(monkeypatch, "/continue")
    assert calls["run_agent"] == []
    assert "not on hold" in out.getvalue()


def test_other_bare_command_words_still_run_their_command(monkeypatch, out, session, calls):
    seen = []
    monkeypatch.setitem(cli.COMMANDS, "status", lambda rest: seen.append("status"))
    _type(monkeypatch, "status")
    assert seen == ["status"]
    assert calls["run_agent"] == []


def test_continue_is_not_read_as_a_pause_request():
    assert not cli._is_pause_request("continue")


class _ServerError(Exception):
    status_code = 504


def test_a_temporary_failure_after_work_says_continue_carries_on():
    answer = A._fallback_answer("partial shell output", _ServerError("stream idle timeout"))
    assert 'send "continue" to carry on' in answer
    assert "partial shell output" in answer


def test_a_permanent_failure_does_not_offer_continue():
    answer = A._fallback_answer("partial shell output", "boom")
    assert "continue" not in answer


def test_no_tool_output_means_no_continue_line():
    answer = A._fallback_answer("", _ServerError("stream idle timeout"))
    assert "carry on" not in answer
