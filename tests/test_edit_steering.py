"""The reminders that ask for a fix or for a missing part tell the model to change only that part with edit_file,
not to rewrite a long file. edit_steering=0 leaves them as they were."""
import pytest

from agent8088 import completion as c


def _texts():
    return {
        "failing_check": c.failing_check_nudge("check_app -> index.html: smoke test FAILED - page error").text,
        "write_problem": c.write_problems_nudge({"game.js": "line 400 does not parse"}).text,
        "subgoals_evidence": c.subgoals_nudge(["export the list"], evidence=True).text,
        "subgoals": c.subgoals_nudge(["export the list"]).text,
    }


def test_the_fix_reminders_say_to_change_only_the_wrong_lines():
    texts = _texts()
    for kind in ("failing_check", "write_problem"):
        assert "Change only the lines that are wrong with edit_file" in texts[kind]
        assert "do not rewrite a long file" in texts[kind]


def test_the_missing_part_reminders_say_to_add_to_the_existing_file():
    texts = _texts()
    for kind in ("subgoals_evidence", "subgoals"):
        assert "Add each part to the existing file with edit_file" in texts[kind]
        assert "do not rewrite a long file" in texts[kind]


def test_the_steering_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(c, "EDIT_STEERING", False)
    assert c.steer_fix() == "" and c.steer_add() == ""
    for text in _texts().values():
        assert "edit_file" not in text.replace("fix the line named with edit_file", "")
        assert "do not rewrite" not in text


def test_the_reminders_still_end_by_asking_to_continue():
    texts = _texts()
    assert texts["failing_check"].startswith("The latest automated check failed")
    assert "Fix the cause and run the check again" in texts["failing_check"]
    assert "Continue with those parts" in texts["subgoals"]


def test_the_engine_default_is_on_and_follows_the_setting(engine):
    assert engine.EDIT_STEERING is True
    assert engine.completion_checks.EDIT_STEERING is True


def test_the_smoke_test_reminder_carries_the_steering(engine, monkeypatch):
    # the smoke-test reminder is built in the engine from the same helper
    assert engine.completion_checks.steer_fix().strip().startswith("Change only the lines that are wrong")
