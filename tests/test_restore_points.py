"""A run that ends verified leaves a restore point of the files it changed, restored only when a person asks.

The backups keep a file's original; a restore point keeps the last state that checked out, so a later run that breaks
working files can be undone with /restore. Nothing is restored automatically, and the current files are backed up first.
"""
import io

import pytest
from rich.console import Console

from agent8088 import cli
from agent8088.trajectory import TrajectoryState


@pytest.fixture
def eng(engine, tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(engine, "_agent_data_dir", lambda: data)
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(engine, "RESTORE_POINTS", True)
    monkeypatch.setattr(engine, "DISPOSABLE_CONTAINER", False)
    monkeypatch.setattr(engine, "_restore_last_signature", ())
    (tmp_path / "project").mkdir()
    return engine


def _run_that_wrote(tmp_path, *contents):
    t = TrajectoryState({}, goal="build the game", message_count=1)
    paths = []
    for number, text in enumerate(contents):
        path = tmp_path / "project" / f"f{number}.js"
        path.write_text(text, encoding="utf-8")
        op = t.before_tool("write_file")
        t.after_tool(op, "wrote", failed=False, blocked=False, mutated=True, path=str(path))
        paths.append(path)
    return t, paths


def test_a_verified_run_saves_a_point_and_it_restores(eng, tmp_path):
    t, paths = _run_that_wrote(tmp_path, "good one", "good two")
    point = eng._save_restore_point(t, "VERIFIED")
    assert point
    listed = eng.list_restore_points(str(eng.PROJECT_ROOT))
    assert [p["id"] for p in listed] == [point] and len(listed[0]["files"]) == 2
    paths[0].write_text("broken", encoding="utf-8")
    written = eng.restore_from_point(point)
    assert sorted(written) == sorted(str(p.resolve()) for p in paths)
    assert paths[0].read_text(encoding="utf-8") == "good one"


def test_the_same_state_is_saved_once_and_old_points_are_pruned(eng, tmp_path, monkeypatch):
    t, paths = _run_that_wrote(tmp_path, "a")
    assert eng._save_restore_point(t, "VERIFIED")
    assert eng._save_restore_point(t, "VERIFIED") == ""
    monkeypatch.setattr(eng, "RESTORE_POINT_KEEP", 2)
    for n in range(3):
        paths[0].write_text(f"v{n}", encoding="utf-8")
        import os, time
        os.utime(paths[0], (time.time() + n + 1, time.time() + n + 1))
        eng._save_restore_point(t, "PARTLY VERIFIED")
    assert len(eng.list_restore_points()) == 2


def test_off_eval_mode_or_too_large_saves_nothing(eng, tmp_path, monkeypatch):
    t, _ = _run_that_wrote(tmp_path, "x" * 100)
    monkeypatch.setattr(eng, "RESTORE_POINTS", False)
    assert eng._save_restore_point(t, "VERIFIED") == ""
    monkeypatch.setattr(eng, "RESTORE_POINTS", True)
    monkeypatch.setattr(eng, "RESTORE_POINT_MAX_BYTES", 10)
    assert eng._save_restore_point(t, "VERIFIED") == ""


@pytest.fixture
def out(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, force_terminal=False, width=200))
    return buf


def test_restore_command_lists_and_asks_before_writing(eng, tmp_path, out, monkeypatch):
    t, paths = _run_that_wrote(tmp_path, "good")
    eng._save_restore_point(t, "VERIFIED")
    paths[0].write_text("broken", encoding="utf-8")
    cli.cmd_restore("")
    assert "VERIFIED" in out.getvalue() and "1 file(s)" in out.getvalue()
    monkeypatch.setattr(cli.console, "input", lambda *_a, **_k: "n")
    cli.cmd_restore("1")
    assert paths[0].read_text(encoding="utf-8") == "broken" and "nothing restored" in out.getvalue()
    monkeypatch.setattr(cli.console, "input", lambda *_a, **_k: "y")
    cli.cmd_restore("1")
    assert paths[0].read_text(encoding="utf-8") == "good" and "restored 1 file(s)" in out.getvalue()
