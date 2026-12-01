"""At the end of a run, pages that are still broken as delivered are named in the notes, however the run ended."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import ui_fixtures as F  # noqa: E402

from agent8088 import integrity  # noqa: E402
from agent8088.trajectory import TrajectoryState  # noqa: E402


def test_repeated_lexical_name_across_classic_scripts_is_found(tmp_path):
    found = integrity.duplicate_declarations(F.duplicate_declaration_pages(tmp_path))
    assert "WIDTH" in found and "constants.js" in found and "game.js" in found


def test_modules_and_clean_pages_are_quiet(tmp_path):
    assert integrity.duplicate_declarations(F.module_scripts_page(tmp_path / "m")) == ""
    assert integrity.duplicate_declarations(F.clean_page(tmp_path / "c")) == ""
    assert integrity.duplicate_declarations(tmp_path / "missing.html") == ""
    (tmp_path / "x.txt").write_text("const A = 1;")
    assert integrity.duplicate_declarations(tmp_path / "x.txt") == ""


def test_var_and_function_redeclarations_are_not_flagged(tmp_path):
    (tmp_path / "a.js").write_text("var n = 1;\nfunction f() {}\n")
    (tmp_path / "b.js").write_text("var n = 2;\nfunction f() {}\n")
    page = tmp_path / "index.html"
    page.write_text('<script src="a.js"></script><script src="b.js"></script>')
    assert integrity.duplicate_declarations(page) == ""


def test_exit_problems_formats_and_caps():
    assert integrity.exit_problems({}, []) == ""
    many = {f"/w/f{i}.js": f"line {i}: bad" for i in range(7)}
    note = integrity.exit_problems(many, [])
    assert note.startswith("Not working as delivered: f0.js: line 0: bad;") and "(and 3 more)" in note


@pytest.fixture
def project(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(engine, "ALLOWED_PATHS", [tmp_path])
    monkeypatch.setattr(engine, "ARTIFACTS_ROOT", tmp_path / "artifacts")
    return tmp_path


def _broken_run(project):
    page = F.missing_script_page(project)
    state = TrajectoryState({}, goal="build it", message_count=1, workspace=str(project))
    state.note_write_problem(str(page), "points at missing local files: game.js, style.css")
    return state


def test_every_way_of_finishing_gets_the_note_when_on(engine, project, monkeypatch):
    monkeypatch.setattr(engine, "EXIT_INTEGRITY_NOTE", True)
    out = engine._with_task_notes("Done.", _broken_run(project))
    assert "Not working as delivered: index.html: points at local files that are not there: style.css, game.js" in out


def test_off_by_default_changes_nothing(engine, project):
    assert engine.EXIT_INTEGRITY_NOTE is False
    assert "Not working as delivered" not in engine._with_task_notes("Done.", _broken_run(project))


def test_a_problem_fixed_since_is_not_reported(engine, project, monkeypatch):
    monkeypatch.setattr(engine, "EXIT_INTEGRITY_NOTE", True)
    state = _broken_run(project)
    (project / "game.js").write_text(F.CLEAN_SCRIPT)
    (project / "style.css").write_text("body{}")
    assert "Not working as delivered" not in engine._with_task_notes("Done.", state)
