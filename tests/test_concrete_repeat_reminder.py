"""A reminder repeated again and again names one short open item and, later, a way to finish."""
from agent8088 import completion as c
from agent8088 import trajectory

LONG = ("parts of the request not found in the delivered files: This is a visual-first challenge: the result should feel "
        "like a tiny game someone would want to play, not a dashboard, technical demo or flat placeholder, with a clear "
        "goal, readable controls and a layout that holds together on a small screen")


def _state(root):
    return trajectory.TrajectoryState({}, goal="build the page", message_count=1, workspace=str(root))


def _nudge():
    return c.Nudge("subgoals", "first wording", unmet=LONG)


def test_default_wording_is_unchanged():
    text = c.escalated_text(_nudge())
    assert LONG in text and "say in one sentence" not in text


def test_concise_shortens_the_item_and_offers_a_way_out_from_the_third_time():
    second = c.escalated_text(_nudge(), repeats=1, concise=True)
    third = c.escalated_text(_nudge(), repeats=2, concise=True)
    assert LONG not in second and "..." in second and len(second) < len(c.escalated_text(_nudge()))
    assert "stopping you" not in second
    assert "stopping you" in third and "final answer" in third


def test_short_items_are_left_alone():
    assert c._short_item("game.js") == "game.js"
    assert c._short_item("  two\n  lines ") == "two lines"


def test_engine_counts_repeats_and_uses_concise_only_when_on(engine, monkeypatch, tmp_path):
    t = _state(tmp_path)
    n = _nudge()
    assert engine._completion_nudge_text(t, n) == ("first wording", False)
    text2, rep2 = engine._completion_nudge_text(t, n)
    text3, rep3 = engine._completion_nudge_text(t, n)
    assert rep2 and rep3 and LONG in text2 and LONG in text3 and "stopping you" not in text3   # off: as before
    monkeypatch.setattr(engine, "CONCRETE_REPEAT_REMINDER", True)
    t2 = _state(tmp_path)
    engine._completion_nudge_text(t2, n)
    text2, _ = engine._completion_nudge_text(t2, n)
    text3, _ = engine._completion_nudge_text(t2, n)
    assert "..." in text2 and "stopping you" not in text2 and "stopping you" in text3
