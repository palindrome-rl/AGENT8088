"""Keys typed while a task runs are kept: Enter queues a line, Ctrl+X Ctrl+S sends it now, ESC hands it back.

Asked for: "unlike all other agents, agent8088 doesn't queue the next command and doesn't have a combo like ctrl-x
ctrl-s to send immediately - you can't type the next thing while the current task is being worked on". The run's key
watcher used to read and discard every key except ESC.
"""

import io
import threading
from contextlib import nullcontext

import pytest
from rich.console import Console

from agent8088 import cli
from agent8088 import typeahead
from agent8088.typeahead import CTRL_S, CTRL_U, CTRL_X, SEND_NOW, TypeAhead


def _type(t: TypeAhead, text: str):
    actions = [t.feed(ch) for ch in text]
    return [a for a in actions if a]


def test_enter_queues_lines_in_order():
    t = TypeAhead()
    _type(t, "first\rsecond\n")
    assert t.pop_line() == "first" and t.pop_line() == "second" and t.pop_line() == ""


def test_backspace_and_ctrl_u_edit_the_line():
    t = TypeAhead()
    _type(t, "helo\x7flo")
    assert t.take_partial() == "hello"
    _type(t, "junk" + CTRL_U + "ok\x08K")
    assert t.take_partial() == "oK"


def test_blank_lines_and_control_keys_are_not_queued():
    t = TypeAhead()
    _type(t, "\r   \r\x01\x02\t")
    assert t.pop_line() == "" and t.take_partial() == ""


def test_ctrl_x_ctrl_s_sends_the_typed_line_now_ahead_of_the_queue():
    t = TypeAhead()
    _type(t, "later\r")
    actions = _type(t, "urgent" + CTRL_X + CTRL_S)
    assert actions == [SEND_NOW]
    assert t.pop_line() == "urgent" and t.pop_line() == "later"


def test_ctrl_x_ctrl_s_with_nothing_typed_does_nothing():
    t = TypeAhead()
    assert _type(t, CTRL_X + CTRL_S) == []


def test_ctrl_x_then_another_key_is_just_that_key():
    t = TypeAhead()
    _type(t, CTRL_X + "a")
    assert t.take_partial() == "a"


def test_recall_all_gives_back_everything_and_queues_nothing():
    t = TypeAhead()
    _type(t, "one\rtwo\rthr")
    assert t.recall_all() == "one two thr"
    assert t.pop_line() == "" and t.take_partial() == ""


def test_status_shows_what_was_typed_and_the_keys():
    t = TypeAhead()
    assert t.status() == ""
    _type(t, "fix the tests\rand th")
    status = t.status()
    assert "1 queued (next: fix the tests)" in status and "typing: and th" in status
    assert "ctrl+x ctrl+s" in status


def test_limits_hold():
    t = TypeAhead()
    _type(t, "x" * (typeahead.MAX_LINE_CHARS + 50))
    assert len(t.take_partial()) == typeahead.MAX_LINE_CHARS
    _type(t, "q\r" * (typeahead.MAX_QUEUED_LINES + 5))
    count = 0
    while t.pop_line():
        count += 1
    assert count == typeahead.MAX_QUEUED_LINES


def test_the_listener_sends_now_and_stops_the_task():
    cli.TYPEAHEAD.clear()
    listener = cli.EscListener()
    for ch in "go" + CTRL_X:
        assert listener._typed(ch) is False
    assert listener._typed(CTRL_S) is True
    assert listener.send_now and listener.triggered.is_set()
    assert cli.TYPEAHEAD.pop_line() == "go"


# --- the REPL ----------------------------------------------------------------------------------------------

@pytest.fixture
def out(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, force_terminal=False, width=200))
    return buf


@pytest.fixture
def session(monkeypatch):
    fresh = cli.Session()
    monkeypatch.setattr(cli, "S", fresh)
    for name in ("_ensure_autosave_session", "_report_pending_capture", "_save_session_safely",
                 "_after_turn_plan_state"):
        monkeypatch.setattr(cli, name, lambda *a, **k: None)
    monkeypatch.setattr(cli, "_await_memory_capture", lambda *a, **k: None)
    cli.TYPEAHEAD.clear()
    monkeypatch.setattr(cli, "_next_prompt_text", "")
    yield fresh
    cli.TYPEAHEAD.clear()


def _fake_esc(typed: str, *, interrupt: bool):
    """An EscListener stand-in that 'types' while the task runs."""
    class _Esc:
        _active = False

        def __init__(self):
            self.triggered = threading.Event()
            self.send_now = False

        def __enter__(self):
            for ch in typed:
                if cli.TYPEAHEAD.feed(ch) == SEND_NOW:
                    self.send_now = True
                    self.triggered.set()
            if interrupt:
                self.triggered.set()
            return self

        def __exit__(self, *exc):
            return False

        def paused(self):
            return nullcontext()
    return _Esc


def test_a_line_typed_during_a_task_runs_after_it(monkeypatch, out, session):
    monkeypatch.setattr(cli, "EscListener", _fake_esc("and add a README\r", interrupt=False))
    ran = []

    def run_agent(messages, **kwargs):
        ran.append(messages[-1]["content"])
        monkeypatch.setattr(cli, "EscListener", _fake_esc("", interrupt=False))
        return "ok"

    monkeypatch.setattr(cli.A, "run_agent", run_agent)
    lines = iter(["build the app", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda: next(lines))
    cli._repl_turns()
    assert ran == ["build the app", "and add a README"]
    assert "typed while the last task ran" in out.getvalue()


def test_send_now_stops_the_task_and_runs_the_line_next(monkeypatch, out, session):
    monkeypatch.setattr(cli, "EscListener", _fake_esc("stop, use port 9000" + CTRL_X + CTRL_S, interrupt=False))
    ran = []

    def run_agent(messages, *, interrupt_check=None, **kwargs):
        ran.append(messages[-1]["content"])
        if interrupt_check and interrupt_check():
            monkeypatch.setattr(cli, "EscListener", _fake_esc("", interrupt=False))
            raise cli.A.AgentInterrupted()
        return "ok"

    monkeypatch.setattr(cli.A, "run_agent", run_agent)
    lines = iter(["build the app", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda: next(lines))
    cli._repl_turns()
    assert ran == ["build the app", "stop, use port 9000"]
    assert "stopped to send your message" in out.getvalue()


def test_after_esc_nothing_runs_by_itself_and_the_text_comes_back(monkeypatch, out, session):
    monkeypatch.setattr(cli, "EscListener", _fake_esc("next thing\rhalf", interrupt=True))
    ran = []

    def run_agent(messages, *, interrupt_check=None, **kwargs):
        ran.append(messages[-1]["content"])
        raise cli.A.AgentInterrupted()

    monkeypatch.setattr(cli.A, "run_agent", run_agent)
    lines = iter(["build the app", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda: next(lines))
    cli._repl_turns()
    assert ran == ["build the app"]
    assert cli._take_prompt_start() == "next thing half"
    assert cli._take_prompt_start() == ""
