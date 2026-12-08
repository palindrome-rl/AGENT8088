"""A reply in the middle of a run that only announces the next step, while a named file is still missing, is sent back.

Seen in a benchmark run (Qwen4 35B, pelican game): after two tool calls the model answered "Let me fetch the data ...", "Now
creating the files." five times; each one spent a completion nudge, the budget ran out and the run ended with index.html never
written. The start-of-run check did not match those sentences and only covers the time before the first tool call."""
import pytest

from agent8088 import completion as cc
from tests.test_completion_pipeline import (  # noqa: F401
    Script,
    _call,
    eng,
    failing_then_ok,
    run,
)


@pytest.mark.parametrize("reply", [
    "Let me inspect the workspace and available tooling.",
    "Workspace confirmed. Now let me fetch the NVDA price data.",
    "I have the workspace and tooling confirmed. Now creating the files.",
    "Let me fetch the NVDA data and start building the SVG in parallel.",
    "The shell guard flagged the command because it contained web-client names. Let me run a clean inspection.",
    "Next, I'll write index.html.",
])
def test_replies_that_only_announce_the_next_step(reply):
    assert cc.announces_action(reply)


@pytest.mark.parametrize("reply", [
    "",
    "index.html is written and the game runs.",
    "Done. The page is saved as index.html.",
    "I could not fetch the data: the network is blocked. I will build with sample numbers instead.",
    "Should I start with the SVG or the data?",
    "Now creating the files:\n```\nindex.html\n```",
    "Here is the summary. Next I'll write the file.",
    "I created index.html. Now let me test it.",
    "Let me explain how it works: " + "the page reads the data and draws the road. " * 12,
    "<tool_call>write_file</tool_call>",
])
def test_answers_and_claims_are_not_announcements(reply):
    assert not cc.announces_action(reply)


def test_the_ask_names_what_is_open_and_offers_a_way_out_from_the_third_time():
    first = cc.announce_only_ask(["missing or empty files: index.html"], 1)
    assert "index.html" in first and "write_file" in first and "stopping you" not in first
    assert "stopping you" in cc.announce_only_ask(["missing or empty files: index.html"], 3)


REQUEST = "Build a page in index.html that shows the data, and save the picture as logo.svg"


def test_a_mid_run_announcement_with_files_missing_is_sent_back_and_the_run_goes_on(eng, monkeypatch, tmp_path):
    script = Script(eng, monkeypatch, [
        _call("execute_shell", command="ls"),
        "Now creating the files.",
        _call("write_file", filename=str(tmp_path / "index.html"), content="<html></html>"),
        _call("write_file", filename=str(tmp_path / "logo.svg"), content="<svg/>"),
        "Wrote index.html and logo.svg.",
    ], tool=failing_then_ok(["listing", "Wrote 13 bytes", "Wrote 6 bytes"]))
    run(eng, REQUEST.replace("index.html", str(tmp_path / "index.html")).replace("logo.svg", str(tmp_path / "logo.svg")),
        script, max_turns=14)
    asks = script.nudges("only said what you will do")
    assert len(asks) == 1
    assert "index.html" in asks[0]
    assert (tmp_path / "index.html").exists()


def test_the_ask_is_bounded_in_a_row_and_the_run_still_ends(eng, monkeypatch, tmp_path):
    script = Script(eng, monkeypatch, [
        _call("execute_shell", command="ls"),
        "Now creating the files.",
    ], tool=failing_then_ok(["listing"]))
    answer = run(eng, REQUEST.replace("index.html", str(tmp_path / "index.html")), script, max_turns=30)
    assert len(script.nudges("only said what you will do")) == eng.ANNOUNCE_ASKS_ROW == 4
    assert script.calls < 30
    assert answer


def test_an_announcement_with_nothing_open_is_left_alone(eng, monkeypatch, tmp_path):
    target = tmp_path / "index.html"
    script = Script(eng, monkeypatch, [
        _call("write_file", filename=str(target), content="<html></html>"),
        "Next, I'll double-check the file.",
        "The page is saved as index.html.",
    ], tool=failing_then_ok(["Wrote 13 bytes"]))
    run(eng, f"Build a page in {target.as_posix()}", script)
    assert not script.nudges("only said what you will do")


def test_the_guard_can_be_turned_off(eng, monkeypatch, tmp_path):
    monkeypatch.setattr(eng, "ANNOUNCE_ASKS_ROW", 0)
    script = Script(eng, monkeypatch, [
        _call("execute_shell", command="ls"),
        "Now creating the files.",
    ], tool=failing_then_ok(["listing"]))
    run(eng, REQUEST.replace("index.html", str(tmp_path / "index.html")), script, max_turns=20)
    assert not script.nudges("only said what you will do")
