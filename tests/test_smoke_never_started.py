"""A smoke test whose command never started is not a pass.

Seen in tests with a small model: the sandbox answered the --help start with its own error ("Error: stat: embedded
null character in path"). That matched no crash pattern, so the script was reported as "compiles and starts without
crashing", the verdict became PARTLY VERIFIED and the verify reminder was cleared, although nothing had run.
"""
import pytest

from agent8088 import app_check
from tests.test_issue_sheet_39b import _script


@pytest.mark.parametrize("output", [
    "Error: stat: embedded null character in path",
    "Error: could not copy the workspace for the read-only sandbox: [Errno 28] No space left on device.",
    'Error: the WSL sandbox cannot reach X:/y: it is not on a drive letter. Nothing was run.\n{"code": "x"}',
    "WSL sandbox is unavailable: wsl.exe was not found.",
])
def test_a_harness_or_sandbox_error_is_not_verified_rather_than_passed(tmp_path, output):
    script = _script(tmp_path, "print('hello')\n")
    report = app_check.check_script(script, run=lambda c, t: output)
    assert report.status == app_check.UNAVAILABLE and not report.failed
    assert "could not start the script" in report.note and "not verified" in report.note


def test_an_exception_from_the_runner_is_not_verified_either(tmp_path):
    script = _script(tmp_path, "print('hello')\n")

    def run(command, timeout):
        raise ValueError("stat: embedded null character in path")

    report = app_check.check_script(script, run=run)
    assert report.status == app_check.UNAVAILABLE and "embedded null character" in report.note


def test_normal_output_still_passes_and_a_real_crash_still_fails(tmp_path):
    script = _script(tmp_path, "print('hello')\n")
    assert app_check.check_script(script, run=lambda c, t: "usage: x.py [-h]\n").status == app_check.PASS
    crash = "Traceback (most recent call last):\n  File \"x.py\", line 1\nNameError: name 'y' is not defined\nCommand exited with status 1."
    assert app_check.check_script(script, run=lambda c, t: crash).status == app_check.FAIL


def test_a_script_error_with_an_exit_status_is_judged_as_before(tmp_path):
    script = _script(tmp_path, "print('hello')\n")
    out = "Error: missing input file\nCommand exited with status 2."
    report = app_check.check_script(script, run=lambda c, t: out)
    assert "could not start the script" not in (report.note or "")
