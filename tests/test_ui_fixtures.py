"""The shared UI fixtures behave as described, so later checks can rely on them."""
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import ui_fixtures as F  # noqa: E402

from agent8088 import write_checks as W  # noqa: E402

NODE = shutil.which("node")


def test_clean_page_has_no_problem(tmp_path):
    page = F.clean_page(tmp_path)
    assert W.check_file(page, NODE) == ""
    assert (tmp_path / "game.js").is_file()


def test_missing_script_page_names_the_missing_files(tmp_path):
    problem = W.check_file(F.missing_script_page(tmp_path), NODE)
    assert "game.js" in problem


@pytest.mark.skipif(NODE is None, reason="node is needed to parse a script")
def test_syntax_error_script_does_not_parse(tmp_path):
    F.syntax_error_page(tmp_path)
    assert W.check_file(tmp_path / "game.js", NODE) != ""


def test_duplicate_pages_really_declare_the_same_name_twice(tmp_path):
    F.duplicate_declaration_pages(tmp_path)
    names = [re.findall(r"^const (\w+)", (tmp_path / f).read_text(), re.M) for f in ("constants.js", "game.js")]
    assert set(names[0]) & set(names[1]) == {"WIDTH"}


def test_module_page_marks_its_scripts_as_modules(tmp_path):
    assert F.module_scripts_page(tmp_path).read_text().count('type="module"') == 2


def test_page_shapes(tmp_path):
    assert "2400px" in F.scrolling_page(tmp_path / "s").read_text()
    assert "overflow:hidden" in F.clipped_text_page(tmp_path / "c").read_text()
    assert "fillRect" not in F.blank_canvas_page(tmp_path / "b").read_text()


def test_recorded_args_are_rejected_by_a_strict_parse():
    for name, raw in F.RECORDED_BAD_ARGS.items():
        with pytest.raises(ValueError):
            json.loads(raw)
