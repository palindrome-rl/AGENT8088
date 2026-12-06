"""A value the model wrapped in JSON quotes is unwrapped before the tool reads it.

Seen in use: a model put every argument in JSON quotes inside a raw-text tool call format, so write_file got
mode=' "overwrite"' (refused three times) and then a whole file as one quoted line, which was written as one
line of literal backslash-n sequences.
"""

import json

import pytest

from agent8088 import quoted_args


@pytest.mark.parametrize("raw, expected", [
    (' "overwrite"', "overwrite"),
    ('"append"', "append"),
    ("'append'", "append"),
    ('  "notes.txt"  ', "notes.txt"),
    ('"src/app/main.py"', "src/app/main.py"),
])
def test_a_single_quoted_token_loses_its_quotes(raw, expected):
    assert quoted_args.unwrap_token(raw) == expected


@pytest.mark.parametrize("raw", [
    "overwrite",
    '"two words"',
    '"mismatched\'',
    '"a"b"',
    '""',
    'say "hi"',
    42,
    None,
])
def test_anything_else_is_left_as_it_is(raw):
    assert quoted_args.unwrap_token(raw) == raw


def test_mode_and_filename_are_repaired():
    args = {"filename": '"c.py"', "mode": ' "overwrite"', "content": "x = 1\n"}
    fixed, note = quoted_args.normalize("write_file", args)
    assert fixed == {"filename": "c.py", "mode": "overwrite", "content": "x = 1\n"}
    assert note == ""
    assert args["mode"] == ' "overwrite"'  # the caller's dict is untouched


@pytest.mark.parametrize("key", ["query", "command", "pattern", "old_string", "new_string", "code", "text"])
def test_arguments_where_quotes_matter_are_never_touched(key):
    args = {key: '"exact"'}
    fixed, note = quoted_args.normalize("any_tool", args)
    assert fixed is args and note == ""


def test_a_file_sent_as_one_json_string_is_decoded_with_a_note():
    text = '#!/usr/bin/env python3\n"""Small C compiler."""\nimport sys\n'
    args = {"filename": "c_compiler.py", "content": json.dumps(text), "mode": "overwrite"}
    fixed, note = quoted_args.normalize("write_file", args)
    assert fixed["content"] == text
    assert "decoded into 3 lines" in note


@pytest.mark.parametrize("content", [
    "line one\nline two\n",                 # ordinary text with real line breaks
    '"just a quoted one-liner"',              # decodes to text with no line break
    '"not \\q valid json"',                  # not a JSON string
    'print("a\\nb")',                         # code that contains an escape, not a wrapped file
])
def test_ordinary_content_is_left_alone(content):
    args = {"filename": "f.py", "content": content}
    fixed, note = quoted_args.normalize("write_file", args)
    assert fixed["content"] == content and note == ""


def test_a_json_file_keeps_a_json_string_as_its_content():
    content = json.dumps("a\nb")
    fixed, note = quoted_args.normalize("write_file", {"filename": "data.json", "content": content})
    assert fixed["content"] == content and note == ""


def test_other_tools_content_is_not_decoded():
    content = json.dumps("a\nb")
    fixed, _ = quoted_args.normalize("edit_file", {"filename": "f.py", "new_string": content})
    assert fixed["new_string"] == content


@pytest.fixture
def setup(engine, tmp_path):
    engine.ALLOWED_PATHS = [tmp_path]
    engine.PERMISSION_MODE = "full-auto"
    engine.PLAN_AUDIT = False
    engine.reset_turn_counters()
    return engine, tmp_path


def test_write_file_through_exec_tool_writes_real_lines(setup):
    engine, tmp = setup
    target = tmp / "out.py"
    text = "a = 1\nb = 2\n"
    result = engine.exec_tool("write_file", json.dumps(
        {"filename": str(target), "content": json.dumps(text), "mode": ' "overwrite"'}))
    assert "invalid arguments" not in result
    assert target.read_text(encoding="utf-8") == text
    assert "decoded into 2 lines" in result


def test_quoted_append_mode_appends(setup):
    engine, tmp = setup
    target = tmp / "log.txt"
    engine.exec_tool("write_file", json.dumps({"filename": str(target), "content": "one\n"}))
    result = engine.exec_tool("write_file", json.dumps(
        {"filename": str(target), "content": "two\n", "mode": "'append'"}))
    assert result.startswith("Appended"), result
    assert target.read_text(encoding="utf-8") == "one\ntwo\n"


def test_a_real_bad_mode_is_still_refused(setup):
    engine, tmp = setup
    target = tmp / "x.txt"
    result = engine.exec_tool("write_file", json.dumps({"filename": str(target), "content": "x", "mode": '"prepend"'}))
    assert "'mode' must be" in result and not target.exists()
