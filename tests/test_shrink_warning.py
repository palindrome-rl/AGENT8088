"""A whole-file rewrite that makes an existing file much smaller says so in its result.

Small models in our tests replaced a working file with a string of small fragments, each a full rewrite, and ended
with a stub. The warning never blocks the write; appends, edits, new files and small files are left alone.
"""
import pytest


@pytest.fixture
def eng(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(engine, "ALLOWED_PATHS", [tmp_path])
    return engine


def _rewrite(eng, path, text, mode=""):
    args = {"filename": str(path), "content": text}
    if mode:
        args["mode"] = mode
    before = eng._rewrite_size_before("write_file", args)
    path.write_text(text, encoding="utf-8")
    return eng._shrink_note("write_file", args, True, before)


def test_a_rewrite_to_a_fragment_is_warned_about(eng, tmp_path):
    page = tmp_path / "game.js"
    page.write_text("x" * 20000, encoding="utf-8")
    note = _rewrite(eng, page, "y" * 1000)
    assert "20,000 to 1,000 bytes" in note and "edit_file" in note
    assert page.read_text(encoding="utf-8") == "y" * 1000, "the write itself is never blocked"


@pytest.mark.parametrize("before, after", [(20000, 15000), (1500, 10)])
def test_modest_shrinks_and_small_files_are_not(eng, tmp_path, before, after):
    page = tmp_path / "a.js"
    page.write_text("x" * before, encoding="utf-8")
    assert _rewrite(eng, page, "y" * after) == ""


def test_appends_edits_and_new_files_are_not(eng, tmp_path):
    page = tmp_path / "a.js"
    page.write_text("x" * 20000, encoding="utf-8")
    assert eng._rewrite_size_before("write_file", {"filename": str(page), "mode": "append"}) == 0
    assert eng._rewrite_size_before("edit_file", {"filename": str(page)}) == 0
    assert eng._rewrite_size_before("write_file", {"filename": str(tmp_path / "new.js")}) == 0
