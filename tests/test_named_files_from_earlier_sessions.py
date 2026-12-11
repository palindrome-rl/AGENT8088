"""A long project is built over many sessions, and its request lists files by short names.

Two shapes made the completion check call finished work "missing or empty" in a multi-session build, each time
sending the model back to prove files it had already built:
- a name written as the tail of a long address, `.../ne_10m_lakes.zip`, was looked for at the project root;
- a script listed by its short name (`01_boundaries.py`) while the request names its folder (`pipeline/`) was looked
  for at the root, because only files written in THIS session counted as being in that folder, not the ones an earlier
  session had left there.
"""
from pathlib import Path

from agent8088 import completion as c

REQUEST = ("Create pipeline/common.py with the shared helpers. Then write 01_boundaries.py and 05_climate.py. "
           "Save the lakes as `.../ne_10m_lakes.zip` and the results as data/interim/climate.csv.")


def _write(path: Path, text="x = 1\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def _missing(tmp_path, request=REQUEST, written=()):
    return c.missing_outputs(request, "done", list(written), [tmp_path], [tmp_path / "artifacts"])


def _earlier_session_work(tmp_path):
    _write(tmp_path / "pipeline" / "common.py")
    _write(tmp_path / "pipeline" / "01_boundaries.py")
    _write(tmp_path / "pipeline" / "05_climate.py")
    _write(tmp_path / "data" / "interim" / "climate.csv", "id,v\n1,2\n")


def test_a_name_that_is_only_the_tail_of_an_address_is_not_a_deliverable():
    named = c.named_output_paths(REQUEST)
    assert not any(p.startswith("...") for p in named), named
    assert "pipeline/common.py" in named and "data/interim/climate.csv" in named


def test_a_real_parent_folder_path_is_still_a_named_path():
    assert "../out/result.txt" in c.named_output_paths("Write the report to ../out/result.txt.")


def test_files_from_earlier_sessions_in_the_named_folder_are_not_missing(tmp_path):
    _earlier_session_work(tmp_path)
    assert _missing(tmp_path) == []


def test_a_file_of_that_name_in_a_folder_the_request_does_not_name_does_not_count(tmp_path):
    _earlier_session_work(tmp_path)
    (tmp_path / "pipeline" / "01_boundaries.py").unlink()
    _write(tmp_path / "scratch" / "01_boundaries.py")
    assert any(m.startswith("01_boundaries.py") for m in _missing(tmp_path))


def test_an_empty_file_in_the_named_folder_is_still_missing(tmp_path):
    _earlier_session_work(tmp_path)
    (tmp_path / "pipeline" / "05_climate.py").write_text("", encoding="utf-8")
    assert any(m.startswith("05_climate.py") for m in _missing(tmp_path))


def test_a_file_that_exists_nowhere_is_still_missing(tmp_path):
    _earlier_session_work(tmp_path)
    (tmp_path / "pipeline" / "01_boundaries.py").unlink()
    assert any(m.startswith("01_boundaries.py") for m in _missing(tmp_path))


def test_an_explicit_root_path_is_not_satisfied_by_the_named_folder(tmp_path):
    _write(tmp_path / "pipeline" / "common.py")
    _write(tmp_path / "pipeline" / "server.js")
    missing = _missing(tmp_path, "Create pipeline/common.py. Create ./server.js at the workspace root.")
    assert any("server.js" in m for m in missing)


def test_a_file_only_in_the_artifacts_folder_is_still_reported_as_misplaced(tmp_path):
    _write(tmp_path / "pipeline" / "common.py")
    _write(tmp_path / "artifacts" / "pipeline" / "01_boundaries.py")
    missing = _missing(tmp_path, "Create pipeline/common.py and then write 01_boundaries.py.")
    assert any(m.startswith("01_boundaries.py") for m in missing)
