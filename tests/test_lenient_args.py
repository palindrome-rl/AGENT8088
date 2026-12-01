"""Almost-JSON tool arguments are repaired when the call is clear, and never when it is not."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import ui_fixtures as F  # noqa: E402

from agent8088 import lenient_args as L  # noqa: E402


def test_unquoted_key_is_quoted_and_the_content_is_untouched():
    got = L.recover(F.RECORDED_BAD_ARGS["unquoted_key"])
    assert got == {"filename": "game.js", "content": "let x = 1;\n", "mode": "overwrite"}


def test_marker_prefix_trailing_text_and_single_quotes():
    assert L.recover(F.RECORDED_BAD_ARGS["marker_prefix"]) == {"filename": "notes.md", "content": "hi"}
    assert L.recover(F.RECORDED_BAD_ARGS["trailing_text"]) == {"filename": "a.txt", "content": "x"}
    assert L.recover(F.RECORDED_BAD_ARGS["single_quotes"]) == {"filename": "a.txt", "content": "x"}


def test_a_cut_off_call_is_never_recovered():
    assert L.recover(F.RECORDED_BAD_ARGS["cut_off"]) is None


def test_text_that_looks_like_a_key_inside_a_string_is_left_alone():
    got = L.recover('{filename: "a.js", "content": "x = {mode: 1}; // note: done"}')
    assert got == {"filename": "a.js", "content": "x = {mode: 1}; // note: done"}


@pytest.mark.parametrize("raw", [
    '{"a": 1} {"b": 2}',            # two objects: not one call
    '{"a": 1}, {"b": 2}',
    'prose first {"a": 1}',          # something before the object
    '[1, 2, 3]',                     # not an object
    '',
    'no json here',
    '{"a": nope}',                  # still not JSON after the repair
])
def test_refuses_what_is_not_clearly_one_call(raw):
    assert L.recover(raw) is None


def test_engine_uses_it_only_when_switched_on(engine, monkeypatch):
    raw = F.RECORDED_BAD_ARGS["unquoted_key"]
    assert engine.LENIENT_TOOL_ARGS is False
    with pytest.raises(ValueError):
        engine._loads_tool_args(raw)
    monkeypatch.setattr(engine, "LENIENT_TOOL_ARGS", True)
    assert engine._loads_tool_args(raw)["mode"] == "overwrite"
    with pytest.raises(ValueError):
        engine._loads_tool_args(F.RECORDED_BAD_ARGS["cut_off"])
    assert engine._loads_tool_args('{"a": 1}') == {"a": 1}      # valid input is untouched
    assert json.loads('{"a": 1}') == {"a": 1}
