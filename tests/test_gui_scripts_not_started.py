"""A Python script that opens a window is not started by the smoke test, and the sandbox note says why.

Seen in tests with a small model: a tkinter script could not run in the sandbox (no display, no tkinter), and the
model was never told. A window program that does start just waits for the short clock, which used to read as a pass.
"""
import pytest

from agent8088 import app_check
from tests.test_issue_sheet_39b import _script


@pytest.mark.parametrize("source, toolkit", [
    ("import tkinter as tk\nroot = tk.Tk()\nroot.mainloop()\n", "tkinter"),
    ("from tkinter import Canvas\n", "tkinter"),
    ("import pygame\npygame.init()\n", "pygame"),
    ("from PyQt5.QtWidgets import QApplication\n", "PyQt5"),
    ("import turtle\n", "turtle"),
])
def test_a_window_program_is_not_started_and_not_passed(tmp_path, source, toolkit):
    started = []
    script = _script(tmp_path, source)
    report = app_check.check_script(script, run=lambda c, t: started.append(c) or "")
    assert not started, "a window program must not be started in the sandbox"
    assert report.status == app_check.UNAVAILABLE and not report.failed and report.ask
    assert toolkit in report.note and "no display" in report.note


def test_a_mention_inside_a_string_or_function_is_not_a_window_program(tmp_path):
    script = _script(tmp_path, "def help():\n    return 'import tkinter is not used here'\nprint(help())\n")
    report = app_check.check_script(script, run=lambda c, t: "usage\n")
    assert report.status == app_check.PASS


def test_the_wsl_shell_description_says_there_is_no_display(engine, monkeypatch):
    monkeypatch.setattr(engine, "_wsl_shell_expected", lambda: True)
    spec = {"execute_shell": {"description": "Run a command."}}
    engine._ground_execute_shell_description(spec)
    assert "no display and no tkinter" in spec["execute_shell"]["description"]
