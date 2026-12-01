"""A repeated empty reply is answered with a smaller ask each time, not the same words again."""
from agent8088 import completion as C


def test_first_ask_is_the_usual_one():
    assert C.empty_reply_ask(1) == C.EMPTY_REPLY_ASK
    assert C.empty_reply_ask(0) == C.EMPTY_REPLY_ASK


def test_each_repeat_is_different_and_the_last_offers_a_way_out():
    asks = [C.empty_reply_ask(n) for n in (1, 2, 3, 4)]
    assert len(set(asks)) == 4
    assert "exactly one tool call" in asks[1]
    assert "finish" in asks[2] and "finish" in asks[3]


def test_the_missing_file_is_named_when_known():
    problems = {"/w/index.html": "points at local files that are not there: game.js, style.css"}
    assert C.missing_file_hint(problems) == "game.js"
    assert "write game.js" in C.empty_reply_ask(2, "game.js")
    assert C.missing_file_hint({}) == ""
    assert C.missing_file_hint({"/w/a.py": "line 3: invalid syntax"}) == ""


def test_engine_keeps_the_old_text_unless_switched_on(engine, monkeypatch):
    from agent8088.trajectory import TrajectoryState
    state = TrajectoryState({}, goal="g", message_count=1, workspace=".")
    state.note_write_problem("/w/index.html", "points at local files that are not there: game.js")
    assert engine.ESCALATING_EMPTY_RETRY is False
    assert engine._empty_reply_text(state, 3) == C.EMPTY_REPLY_ASK
    monkeypatch.setattr(engine, "ESCALATING_EMPTY_RETRY", True)
    assert engine._empty_reply_text(state, 1) == C.EMPTY_REPLY_ASK
    assert "write game.js" in engine._empty_reply_text(state, 2)
    assert engine._empty_reply_text(None, 2) == C.empty_reply_ask(2)
