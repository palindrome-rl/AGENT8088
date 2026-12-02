"""The task-state note names the part of a multi-part request to work on next.

Small models in our tests spread their turns across every part of a request, or stopped after the first. One line
naming the next part keeps their focus. A single-part request gets no such line.
"""
from agent8088.trajectory import TrajectoryState


def _state(parts):
    t = TrajectoryState({}, goal="g", message_count=1)
    t.set_subgoals(parts)
    op = t.before_tool("read_text")
    t.after_tool(op, "x", failed=False, blocked=False, mutated=False)
    return t


def test_the_first_open_part_is_named():
    t = _state(["build the page", "add a score counter", "write tests"])
    assert t.next_item_line() == "Next: part 1 of 3, build the page."
    assert "Next: part 1 of 3" in t.state_note()


def test_done_parts_are_skipped_and_a_recheck_comes_after_open_parts():
    t = _state(["build the page", "add a score counter", "write tests"])
    steps = t.subgoals()
    steps[0]["status"] = "done"
    steps[1]["status"] = "recheck"
    assert t.next_item_line() == "Next: part 3 of 3, write tests."
    steps[2]["status"] = "done"
    assert t.next_item_line() == "Next: recheck part 2 of 3, add a score counter."


def test_no_line_for_a_single_part_or_when_everything_is_done():
    assert _state(["build the page"]).next_item_line() == ""
    t = _state(["a b", "c d"])
    for step in t.subgoals():
        step["status"] = "done"
    assert t.next_item_line() == "" and "Next:" not in t.state_note()
