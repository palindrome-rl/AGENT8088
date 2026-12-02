"""A tool result is shown at a size that fits the model's window when tool_result_max_chars is not set.

At 3,000 characters a small model sees the first part of a 20 KB file and rarely pages through the rest. A model with a
larger window has room for more; 32K and below keep 3,000, and a set tool_result_max_chars always wins.
"""
import pytest


@pytest.fixture
def eng(engine, monkeypatch):
    monkeypatch.setattr(engine, "_TOOL_RESULT_CHARS_SET", False)
    monkeypatch.setattr(engine, "TOOL_RESULT_MAX_CHARS", 3000)
    monkeypatch.setattr(engine, "_result_view_window", 0)
    return engine


@pytest.mark.parametrize("window, expected", [(0, 3000), (8192, 3000), (32768, 3000), (65536, 6553),
                                              (131072, 12000), (1_000_000, 12000)])
def test_the_view_follows_the_window(eng, window, expected):
    eng._set_result_view_window(window)
    assert eng._tool_result_limit() == expected


def test_a_set_value_always_wins(eng, monkeypatch):
    monkeypatch.setattr(eng, "_TOOL_RESULT_CHARS_SET", True)
    monkeypatch.setattr(eng, "TOOL_RESULT_MAX_CHARS", 5000)
    eng._set_result_view_window(131072)
    assert eng._tool_result_limit() == 5000


def test_a_long_read_shows_more_at_64k_and_keeps_the_rest_reachable(eng):
    text = "\n".join(f"line {n} " + "x" * 60 for n in range(400))   # about 27 KB
    eng._set_result_view_window(32768)
    small = eng._tool_result_for_model("read_text", text)
    eng._set_result_view_window(65536)
    large = eng._tool_result_for_model("read_text", text)
    assert len(small) < len(large) <= 6553 + 2 * eng.tool_output.MAX_BANNER_DIAGNOSTICS + 400
    assert "read_content" in large
