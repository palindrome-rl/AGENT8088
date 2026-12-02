"""The state that last passed a check is kept during the run, not only when the run ends verified.

A small model can reach a working state and then rewrite it into a broken one. The restore point taken when the run ends
VERIFIED never sees that working state, so one is also taken whenever the changed work is exercised or tested at its
current state, and the end-of-run notes point to it when the run ends worse.
"""
import pytest

from agent8088.trajectory import TrajectoryState


@pytest.fixture
def eng(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "_agent_data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(engine, "RESTORE_POINTS", True)
    monkeypatch.setattr(engine, "DISPOSABLE_CONTAINER", False)
    monkeypatch.setattr(engine, "NOT_VERIFIED_HEADLINE", True)
    monkeypatch.setattr(engine, "_restore_last_signature", ())
    (tmp_path / "project").mkdir()
    return engine


def _write(t, path, text):
    path.write_text(text, encoding="utf-8")
    op = t.before_tool("write_file")
    t.after_tool(op, "wrote", failed=False, blocked=False, mutated=True, path=str(path))


def test_a_point_is_kept_only_while_a_check_passes_and_once_per_state(eng, tmp_path):
    t = TrajectoryState({}, goal="build the game", message_count=1)
    game = tmp_path / "project" / "game.js"
    _write(t, game, "working version")
    assert eng._save_last_good_point(t) == ""          # nothing has run yet
    t.note_ran_ok()
    point = eng._save_last_good_point(t)
    assert point and t.data["restore_point"] == point
    assert eng._save_last_good_point(t) == ""          # same state, no second copy
    assert eng.list_restore_points(str(eng.PROJECT_ROOT))[0]["verdict"] == "CHECK PASSED"


def test_a_run_that_ends_worse_points_to_the_state_that_passed(eng, tmp_path, monkeypatch):
    t = TrajectoryState({}, goal="build the game", message_count=1)
    game = tmp_path / "project" / "game.js"
    _write(t, game, "working version")
    t.note_ran_ok()
    point = eng._save_last_good_point(t)
    _write(t, game, "broken")
    monkeypatch.setattr(eng, "_verdict", lambda *a, **k: ("NOT VERIFIED", "a check failed"))
    answer = eng._with_task_notes("Done.", t)
    assert "An earlier state of the changed files passed a check" in answer
    assert eng.restore_from_point(point) and game.read_text(encoding="utf-8") == "working version"


def test_a_verified_end_still_says_its_point_was_saved_when_taken_during_the_run(eng, tmp_path, monkeypatch):
    t = TrajectoryState({}, goal="build the game", message_count=1)
    _write(t, tmp_path / "project" / "game.js", "working version")
    t.note_ran_ok()
    assert eng._save_last_good_point(t)
    monkeypatch.setattr(eng, "_verdict", lambda *a, **k: ("VERIFIED", "tests passed"))
    answer = eng._with_task_notes("Done.", t)
    assert "A restore point of the changed files was saved" in answer
    assert "An earlier state" not in answer
