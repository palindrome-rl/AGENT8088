"""A run whose written files are still broken is sent back once to fix them.

Small models in our tests ended runs with a page pointing at a script that was never written, and the run ended
normally. The write check is certain about these problems, so the final reply gets one more turn per set of
problems, through the shared completion budget.
"""
import pytest

from agent8088 import completion as c
from agent8088 import trajectory


@pytest.fixture
def eng(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(engine, "ALLOWED_PATHS", [tmp_path])
    monkeypatch.setattr(engine, "ARTIFACTS_ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(engine, "COMPLETION_SMOKE_TEST", "off")
    monkeypatch.setattr(engine, "DISPOSABLE_CONTAINER", False)
    monkeypatch.setattr(engine, "COMPLETION_WRITE_PROBLEMS", True)
    return engine


def _page_without_its_script(eng, tmp_path):
    t = trajectory.TrajectoryState({}, goal="g", message_count=1, workspace=str(tmp_path))
    page = tmp_path / "index.html"
    page.write_text('<canvas></canvas><script src="game.js"></script>', encoding="utf-8")
    op = t.before_tool("write_file")
    t.after_tool(op, "wrote", failed=False, blocked=False, mutated=True, path=str(page))
    eng._write_check_note("write_file", {"filename": str(page)}, True, t)
    assert t.write_problems(), "the write check should have recorded the missing script"
    return t, page


def test_a_page_missing_its_script_is_sent_back_once(eng, tmp_path):
    t, _ = _page_without_its_script(eng, tmp_path)
    first = eng._write_problems_step(t)
    assert first is not None and first.kind == "write_problem"
    assert "index.html" in first.text and "game.js" in first.text
    assert eng._write_problems_step(t) is None, "the same problems are asked about once"


def test_fixed_problems_are_not_asked_about(eng, tmp_path):
    t, page = _page_without_its_script(eng, tmp_path)
    (tmp_path / "game.js").write_text("const x = 1;\n", encoding="utf-8")
    assert eng._write_problems_step(t) is None


def test_it_can_be_turned_off(eng, tmp_path):
    t, _ = _page_without_its_script(eng, tmp_path)
    eng.COMPLETION_WRITE_PROBLEMS = False  # restored by monkeypatch
    assert eng._write_problems_step(t) is None


def test_it_runs_inside_the_completion_checks(eng, tmp_path):
    t, _ = _page_without_its_script(eng, tmp_path)
    nudge = eng._next_completion_nudge(c.ContinuationBudget(limit=3), t, reply="Done, the game is ready.",
                                       request="Build a canvas game page", depth=0)
    assert nudge is not None and nudge.kind == "write_problem"
