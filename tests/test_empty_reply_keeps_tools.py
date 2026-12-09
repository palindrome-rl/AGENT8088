"""An empty reply on a request for work never forbids the tools, and a request for work that ran no tool is not done.

Seen in test runs on a small model:
- "drop the unused columns", "follow RUNBOOK.md" and similar requests were not recognised as work, so an empty first
  reply was answered with "Reply now with your final answer ... do not call any tools" and the run ended in about
  15 seconds with nothing done.
- After some tools had run and no open item was tracked, the same ask made the model finish from memory: it added up
  CSV files in its head instead of with code.
- A run that ended on "Let me explore the workspace structure." before any tool call read as done.
"""
import pytest

from agent8088 import completion as cc
from tests.test_completion_pipeline import (  # noqa: F401
    Script,
    _call,
    eng,
    failing_then_ok,
    run,
)


@pytest.mark.parametrize("request_text", [
    "Drop the legacy_id and fax columns from customers.csv",
    "Free up some disk space in this folder",
    "Email the team the weekly numbers from report.csv",
    "Reset the demo branch to the last release",
    "Follow the steps in RUNBOOK.md",
    "Work through the TODO list in todo.txt",
    "Set the timeout to 30 seconds in config.toml",
    "Bump the version to 2.4.1",
    "Run the migration on dev.db",
    "Move the old logs into archive/",
])
def test_requests_that_were_missed_now_ask_for_work(request_text):
    assert cc.asks_for_work(request_text)


@pytest.mark.parametrize("request_text", [
    "hi",
    "how does the build script work?",
    "What is in data.json?",
    "Explain what the following function does",
    "thanks, that's all",
])
def test_greetings_and_questions_are_still_not_work(request_text):
    assert not cc.asks_for_work(request_text)


def test_an_empty_reply_after_tools_ran_may_still_use_tools(eng, monkeypatch):
    script = Script(eng, monkeypatch, [
        _call("execute_shell", command="ls"),
        "",
        _call("execute_shell", command="python total.py"),
        "The total is 42.",
    ], tool=failing_then_ok(["sales.csv", "42"]))
    answer = run(eng, "Add up the amounts in sales.csv", script)
    assert not script.nudges("do not call any tools")
    assert script.nudges(cc.EMPTY_REPLY_ASK)
    assert answer.startswith("The total is 42.")


def test_a_request_for_work_that_ran_no_tool_is_not_verified(eng, monkeypatch):
    script = Script(eng, monkeypatch, ["Let me explore the workspace structure."])
    answer = run(eng, "Drop the unused columns from customers.csv", script)
    assert answer.startswith("NOT VERIFIED: no tool was run, so none of the requested work was done")


def test_an_empty_run_on_a_request_for_work_is_not_verified(eng, monkeypatch):
    script = Script(eng, monkeypatch, [""])
    answer = run(eng, "Fix the failing test in test_app.py", script)
    assert answer.startswith("NOT VERIFIED: no tool was run")


def test_a_greeting_answered_without_tools_is_not_flagged(eng, monkeypatch):
    script = Script(eng, monkeypatch, ["Hello!"])
    assert run(eng, "hi", script) == "Hello!"


def test_a_question_answered_without_tools_is_not_flagged(eng, monkeypatch):
    script = Script(eng, monkeypatch, ["It is a list of twelve monthly totals."])
    answer = run(eng, "What is in data.json?", script)
    assert not answer.startswith("NOT VERIFIED")
