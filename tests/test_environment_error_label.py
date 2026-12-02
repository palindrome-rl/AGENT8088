"""An operating-system path error inside a tool is reported as the environment's fault, not the model's input.

Seen in tests with a small model: execute_shell failed with "stat: embedded null character in path" from a path the
harness built, and the result said "Inspect the tool schema and correct the input". The model concluded its command
was wrong and stopped checking. An argument the model really got wrong still gets invalid_input.
"""
import json

import pytest


def _call(engine, monkeypatch, error):
    def boom(*a, **k):
        raise error
    monkeypatch.setattr(engine, "run_tool", boom)
    return engine.exec_tool("execute_shell", json.dumps({"command": "python app.py"}))


@pytest.mark.parametrize("message", [
    "stat: embedded null character in path",
    "embedded null byte",
    "lstat: path too long for Windows",
])
def test_path_errors_from_the_system_are_environment_errors(engine, monkeypatch, message):
    result = _call(engine, monkeypatch, ValueError(message))
    assert '"code": "environment"' in result
    assert "not because of your arguments" in result and "Try another way" in result


@pytest.mark.parametrize("error", [ValueError("timeout must be a number"), TypeError("expected str, got list")])
def test_a_bad_argument_is_still_invalid_input(engine, monkeypatch, error):
    result = _call(engine, monkeypatch, error)
    assert '"code": "invalid_input"' in result
