"""A not-found error names what does exist: files with a similar name, or the usual alternative to a missing program.

In tests, failure feedback that named the valid alternatives was acted on far more often by small models than feedback
that only said what failed. The error itself and its code are unchanged; only the hint is added.
"""
import pytest


@pytest.fixture
def eng(engine, tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    monkeypatch.setattr(engine, "PROJECT_ROOT", project)
    monkeypatch.setattr(engine, "ARTIFACTS_ROOT", project / "artifacts")
    return engine


def _missing(path):
    return FileNotFoundError(2, "No such file or directory", str(path))


def test_a_misspelled_file_names_its_neighbour(eng):
    (eng.PROJECT_ROOT / "src" / "game.js").write_text("x", encoding="utf-8")
    text = eng._not_found_tool_error(_missing(eng.PROJECT_ROOT / "src" / "gmae.js"))
    assert text.startswith("Error: File not found:")
    assert "Files with a similar name:" in text and "game.js" in text
    assert '"code": "not_found"' in text


def test_a_file_in_the_wrong_folder_is_found_by_name(eng):
    (eng.PROJECT_ROOT / "src" / "index.html").write_text("x", encoding="utf-8")
    text = eng._not_found_tool_error(_missing(eng.PROJECT_ROOT / "index.html"))
    assert "src" in text and "index.html" in text.split("similar name:")[1]


def test_nothing_close_adds_nothing(eng):
    text = eng._not_found_tool_error(_missing(eng.PROJECT_ROOT / "zzz_unrelated.bin"))
    assert "similar name" not in text


def test_paths_outside_the_project_are_never_listed(eng, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.txt").write_text("x", encoding="utf-8")
    text = eng._not_found_tool_error(_missing(outside / "secrte.txt"))
    assert "similar name" not in text


def test_a_missing_program_names_its_usual_alternative(eng):
    text = eng._not_found_tool_error(FileNotFoundError(2, "No such file or directory", "python"))
    assert "Program not found: python." in text and "Try python3 instead." in text
    unknown = eng._not_found_tool_error(FileNotFoundError(2, "No such file or directory", "frobnicate"))
    assert "Try " not in unknown


def test_the_shell_note_keeps_the_output_and_adds_the_alternative(eng):
    output = "bash: line 1: xxd: command not found\nCommand exited with status 127"
    note = eng._shell_missing_program_note(output)
    assert note.startswith(output)
    assert "'xxd' is not installed" in note and "Try od -A x -t x1z <file> instead." in note
