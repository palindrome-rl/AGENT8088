"""A completion check that fires twice with no tool run in between is said specifically the second time.

Small models in our tests answered the same generic reminder several times in a row with a short promise and no
tool call. The repeat names the open item and the tool; a check that follows real work keeps its normal wording.
"""
from agent8088 import completion as c
from agent8088 import trajectory


def _state(root):
    return trajectory.TrajectoryState({}, goal="build the page", message_count=1, workspace=str(root))


def _nudge():
    return c.outputs_nudge(["game.js"])


def test_first_check_keeps_its_wording(engine, tmp_path):
    t = _state(tmp_path)
    text, repeated = engine._completion_nudge_text(t, _nudge())
    assert text == _nudge().text and not repeated


def test_the_same_check_with_no_tool_in_between_names_item_and_tool(engine, tmp_path):
    t = _state(tmp_path)
    engine._completion_nudge_text(t, _nudge())
    text, repeated = engine._completion_nudge_text(t, _nudge())
    assert repeated
    assert "game.js" in text and "write_file" in text and "called no tool" in text


def test_a_tool_call_in_between_resets_it(engine, tmp_path):
    t = _state(tmp_path)
    engine._completion_nudge_text(t, _nudge())
    op = t.before_tool("read_text")
    t.after_tool(op, "x", failed=False, blocked=False, mutated=False)
    text, repeated = engine._completion_nudge_text(t, _nudge())
    assert not repeated and text == _nudge().text


def test_a_different_check_is_not_a_repeat(engine, tmp_path):
    t = _state(tmp_path)
    engine._completion_nudge_text(t, _nudge())
    text, repeated = engine._completion_nudge_text(t, c.tests_nudge(["a.py"]))
    assert not repeated


def test_every_kind_gets_a_tool_or_a_safe_fallback():
    for nudge in (c.outputs_nudge(["a"]), c.subgoals_nudge(["x y"]), c.tests_nudge(["a.py"]),
                  c.Nudge("unknown_kind", "t")):
        text = c.escalated_text(nudge)
        assert "Call " in text and "Still open:" in text
