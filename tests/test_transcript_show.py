"""/transcript reads the whole conversation back; /show opens any tool call in full.

Asked for: there was no PgUp/PgDn/Home/End scrolling inside agent8088 and no way to open a tool call whose output was
only shown cut short. These commands keep every call's full arguments and result and show them on request.
"""

import io

import pytest
from rich.console import Console

from agent8088 import cli
from agent8088 import transcript_view
from agent8088.transcript_view import ToolLog, call_text, transcript_text


def test_tool_log_matches_results_to_calls_in_order():
    log = ToolLog()
    log.called("read_file", {"path": "a.py"})
    log.called("read_file", {"path": "b.py"})
    log.called("run_shell", {"command": "ls"})
    log.finished("read_file", "A")
    log.finished("run_shell", "listing")
    log.finished("read_file", "B")
    log.finished("harness_notice", "ignored")
    assert [c["result"] for c in log.recent()] == ["A", "B", "listing"]
    assert log.get(2)["arguments"] == {"path": "b.py"} and log.last()["n"] == 3
    assert log.get(99) is None


def test_tool_log_keeps_a_bounded_number_of_calls():
    log = ToolLog(limit=3)
    for i in range(5):
        log.called("t", {"i": i})
    assert [c["n"] for c in log.recent()] == [3, 4, 5]
    assert log.get(1) is None
    log.clear()
    assert log.last() is None
    log.called("t", {})
    assert log.last()["n"] == 1


def test_call_text_shows_every_argument_and_the_whole_result():
    long_result = "\n".join(f"line {i}" for i in range(500))
    text = call_text({"n": 7, "name": "write_file", "arguments": '{"path": "x.py", "content": "a\\nb"}',
                      "result": long_result})
    assert text.startswith("#7 write_file")
    assert "path: x.py" in text and "    content:\n        a\n        b" in text
    assert "line 0" in text and "line 499" in text
    pending = call_text({"n": 1, "name": "run_shell", "arguments": {}, "result": None})
    assert "(none)" in pending and "no result yet" in pending


def test_transcript_text_labels_every_message_and_keeps_it_whole():
    body = "x" * 20000
    messages = [
        {"role": "user", "content": "build it"},
        {"role": "assistant", "content": "on it",
         "tool_calls": [{"function": {"name": "run_shell", "arguments": "{}"}}]},
        {"role": "user", "content": f"Tool result (run_shell):\n{body}"},
        {"role": "user", "content": [{"type": "text", "text": "see"}, {"type": "image_url"}]},
        {"role": "system", "content": "note"},
    ]
    text = transcript_text(messages)
    assert "── you ──\nbuild it" in text
    assert "── agent ──\non it\n(tool calls: run_shell)" in text
    assert "── Tool result (run_shell) ──" in text and body in text
    assert "see <image>" in text and "── harness ──\nnote" in text


# --- the CLI -------------------------------------------------------------------------------------------------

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


def test_the_callbacks_record_full_results_even_with_output_off(out, session):
    session.verbose = "off"
    cli.on_calls([{"name": "run_shell", "arguments": {"command": "make test"}}])
    full = "ok\n" * 3000
    cli.on_result("run_shell", full)
    call = session.tool_log.last()
    assert call["arguments"] == {"command": "make test"} and call["result"] == full


def test_show_lists_calls_and_opens_one_in_full(out, session):
    cli.cmd_show("")
    assert "no tool calls yet" in out.getvalue()
    session.tool_log.called("read_file", {"path": "notes.txt"})
    session.tool_log.finished("read_file", "first\n" + "middle\n" * 400 + "last line")
    cli.cmd_show("")
    listing = out.getvalue()
    assert "#1" in listing and "read_file" in listing and "chars" in listing
    cli.cmd_show("1")
    assert "last line" in out.getvalue() and "path: notes.txt" in out.getvalue()
    cli.cmd_show("#1")
    cli.cmd_show("last")
    cli.cmd_show("42")
    assert "no tool call #42" in out.getvalue()
    cli.cmd_show("nonsense")
    assert "usage: /show" in out.getvalue()


def test_transcript_prints_when_there_is_no_terminal(out, session, monkeypatch):
    cli.cmd_transcript("")
    assert "conversation empty" in out.getvalue()
    session.messages.extend([{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi there"}])
    monkeypatch.setattr(transcript_view, "page", lambda *a, **k: pytest.fail("no viewer without a terminal"))
    cli.cmd_transcript("")
    assert "hello" in out.getvalue() and "hi there" in out.getvalue()


def test_transcript_falls_back_to_print_when_the_viewer_cannot_run(out, session, monkeypatch):
    session.messages.append({"role": "user", "content": "hello"})
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(transcript_view, "page", lambda *a, **k: False)
    cli.cmd_transcript("")
    assert "hello" in out.getvalue()


def test_both_commands_are_registered_and_allowed_on_hold():
    assert cli.COMMANDS["transcript"] is cli.cmd_transcript and cli.COMMANDS["show"] is cli.cmd_show
    assert {"transcript", "show"} <= cli._HOLD_COMMANDS
    assert "transcript" in cli.COMMAND_DETAILS and "show" in cli.COMMAND_DETAILS


def test_reset_clears_the_tool_log(out, session, monkeypatch):
    monkeypatch.setattr(cli, "_save_active_session", lambda *a, **k: None)
    session.tool_log.called("t", {})
    cli.cmd_reset("")
    assert session.tool_log.last() is None


def test_the_viewer_scrolls_searches_and_closes_with_a_fake_terminal():
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    text = "\n".join(f"line {i}" for i in range(300)) + "\nneedle here"
    with create_pipe_input() as pipe:
        # PgDn, End, Home, search for "needle" and Enter, n, then q closes.
        pipe.send_text("\x1b[6~" + "\x1b[F" + "\x1b[H" + "/needle\r" + "n" + "q")
        with create_app_session(input=pipe, output=DummyOutput()):
            assert transcript_view.page(text, title="t") is True
