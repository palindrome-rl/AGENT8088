"""Error lines from the cut middle of a long output are shown beside the cut marker.

A build, install or server log often prints its first, causing error in the middle and ends with unrelated lines.
Head-and-tail clamping dropped that error, and a model rarely pages back for it.
"""
import pytest

from agent8088 import tool_output


def _log(middle: list[str], before: int = 300, after: int = 400) -> str:
    return "\n".join([f"compiling module {i}" for i in range(before)] + middle
                     + [f"bundling chunk {i}" for i in range(after)] + ["Build finished"])


def test_an_error_in_the_cut_middle_is_shown_with_its_line_number():
    text = _log(["src/main.ts:12:5 - error TS2304: Cannot find name 'foo'."])
    shown = tool_output.clamp(text, limit=3_000)

    assert "[error lines from the elided part]" in shown
    assert "line 301: src/main.ts:12:5 - error TS2304: Cannot find name 'foo'." in shown
    assert shown.rstrip().endswith("Build finished")
    assert shown.startswith("compiling module 0")


def test_the_budget_still_holds_with_error_lines():
    middle = [f"ValueError: bad value {i} " + "x" * 150 for i in range(20)]
    text = _log(middle)
    plain = tool_output.clamp("y" * len(text), limit=3_000)
    shown = tool_output.clamp(text, limit=3_000)
    # Same payload budget as an output without errors; only the marker line differs in length.
    assert len(shown) <= len(plain) + 60


def test_at_most_five_distinct_lines_first_ones_kept():
    middle = ["npm ERR! code ENOENT"] * 3 + [f"ModuleNotFoundError: No module named 'm{i}'" for i in range(8)]
    shown = tool_output.clamp(_log(middle), limit=4_000)
    block = shown.split("[error lines from the elided part]\n", 1)[1]
    listed = [line for line in block.splitlines() if line.startswith("line ")]

    assert len(listed) == tool_output.MAX_ELIDED_ERROR_LINES
    assert listed[0].endswith("npm ERR! code ENOENT")
    assert sum("npm ERR!" in line for line in listed) == 1
    assert listed[1].endswith("No module named 'm0'")


def test_long_error_lines_are_shortened():
    shown = tool_output.clamp(_log(["RuntimeError: " + "z" * 1_000]), limit=3_000)
    line = next(line for line in shown.splitlines() if line.startswith("line 301:"))
    assert len(line) <= len("line 301: ") + 200
    assert line.endswith("...")


@pytest.mark.parametrize("line", [
    "Traceback (most recent call last):",
    "ValueError: invalid literal for int()",
    "error: linker `cc` not found",
    "error[E0425]: cannot find value `x` in this scope",
    "main.c:4:10: fatal error: stdio.h: No such file or directory",
    "FAILED tests/test_app.py::test_total - assert 3 == 4",
    "npm ERR! missing script: build",
    "Uncaught TypeError: Cannot read properties of undefined",
    "Error: listen EADDRINUSE: address already in use :::3000",
    "bash: tsc: command not found",
    "panic: runtime error: index out of range",
])
def test_error_lines_are_recognised(line):
    shown = tool_output.clamp(_log([line]), limit=3_000)
    assert "[error lines from the elided part]" in shown


@pytest.mark.parametrize("line", [
    "loading error_handler.py",
    "cc -Werror -O2 main.c",
    "Errors: 0",
    "0 errors, 2 warnings",
    "no failures found",
    "warning: unused variable `x`",
    "  File \"app.py\", line 3, in <module>",
])
def test_lines_that_only_mention_errors_are_not_picked(line):
    shown = tool_output.clamp(_log([line]), limit=3_000)
    assert "[error lines from the elided part]" not in shown


def test_errors_already_visible_in_the_tail_are_not_repeated():
    text = "\n".join(f"step {i}" for i in range(1_000)) + "\nValueError: at the end"
    shown = tool_output.clamp(text, limit=1_000)
    assert "[error lines from the elided part]" not in shown
    assert shown.count("ValueError: at the end") == 1


def test_head_mode_file_reads_are_unchanged():
    text = "line one\n" + "filler\n" * 2_000 + "ValueError: in a source file\n" + "filler\n" * 2_000
    shown = tool_output.clamp(text, limit=500, keep="head")
    assert "error lines" not in shown


def test_a_tiny_budget_gets_no_block():
    text = _log(["ValueError: bad"])
    shown = tool_output.clamp(text, limit=80)
    assert "error lines" not in shown


def test_shell_result_for_the_model_shows_the_middle_error(engine):
    text = _log(["Error: Cannot find module './config.json'"], before=2_000, after=2_000)
    shown = engine._tool_result_for_model("execute_shell", text)

    assert len(shown) < len(text)
    assert "Error: Cannot find module './config.json'" in shown


def test_read_text_results_get_no_block(engine):
    text = "\n".join(["x = 1"] * 3_000 + ["raise ValueError: nope"] + ["y = 2"] * 3_000)
    shown = engine._tool_result_for_model("read_text", text)
    assert "error lines from the elided part" not in shown
