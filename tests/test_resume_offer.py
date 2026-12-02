"""After a run stops partway (a crash, a closed window), the next interactive start offers to resume it, once.

A session file records whether a turn was still running when it was last saved. A turn that finishes, or that the
user interrupts, clears it. Nothing is resumed by itself: the offer only names the /resume command.
"""
import io
import json
import os
import time

import pytest
from rich.console import Console

from agent8088 import cli


@pytest.fixture
def env(tmp_path, monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, force_terminal=False, width=200))
    monkeypatch.setattr(cli, "S", cli.Session())
    directory = tmp_path / "sessions"
    directory.mkdir()
    monkeypatch.setattr(cli, "SESSIONS_DIR", directory)
    monkeypatch.chdir(tmp_path)
    return directory, buf


def _session(directory, name, *, turn_open, workspace=None, parts=(), age=0):
    data = {"version": 2, "name": name, "messages": [], "turn_open": turn_open,
            "workspace": workspace if workspace is not None else os.getcwd(),
            "trajectory_state": {"checklist": [{"name": "Part: " + p, "status": s} for p, s in parts]}}
    path = directory / f"{name}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    if age:
        old = time.time() - age
        os.utime(path, (old, old))
    return path


def test_a_run_that_stopped_partway_is_offered_once(env):
    directory, buf = env
    path = _session(directory, "build-game", turn_open=True,
                    parts=[("page", "done"), ("score", "done"), ("tests", "pending")])
    cli._offer_resume_after_crash()
    text = buf.getvalue()
    assert "/resume build-game" in text and "2 of 3 parts done" in text
    assert json.loads(path.read_text(encoding="utf-8"))["resume_offered"] is True
    buf.truncate(0); buf.seek(0)
    cli._offer_resume_after_crash()
    assert "/resume" not in buf.getvalue(), "offered only once"


def test_a_finished_run_another_folder_or_an_old_run_is_not_offered(env, tmp_path):
    directory, buf = env
    _session(directory, "done-run", turn_open=False)
    cli._offer_resume_after_crash()
    _session(directory, "elsewhere", turn_open=True, workspace=str(tmp_path / "other"))
    cli._offer_resume_after_crash()
    assert "/resume" not in buf.getvalue()
    for f in directory.iterdir():
        f.unlink()
    _session(directory, "old-run", turn_open=True, age=cli.RESUME_OFFER_MAX_AGE + 60)
    cli._offer_resume_after_crash()
    assert "/resume" not in buf.getvalue()


def test_the_newest_session_decides(env):
    directory, buf = env
    _session(directory, "crashed", turn_open=True, age=120)
    _session(directory, "finished-later", turn_open=False)
    cli._offer_resume_after_crash()
    assert "/resume" not in buf.getvalue()


def test_saved_sessions_record_an_open_turn_and_the_folder(env):
    cli.S.turn_open = True
    data = cli.build_session_data("x")
    assert data["turn_open"] is True and data["workspace"] == os.getcwd()
    cli.S.turn_open = False
    assert cli.build_session_data("x")["turn_open"] is False


def _do_chat(monkeypatch, run_agent):
    class Esc:
        _active = False

        def __init__(self):
            import threading
            self.triggered = threading.Event()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(cli, "EscListener", Esc)
    monkeypatch.setattr(cli.A, "run_agent", run_agent)
    monkeypatch.setattr(cli, "_await_memory_capture", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "_after_turn_plan_state", lambda: None)
    cli.S.autosave = True
    cli.do_chat("build the game")


def test_a_finished_turn_clears_the_flag_and_a_crash_leaves_it(env, monkeypatch):
    directory, _ = env

    def finishes(messages, **kwargs):
        kwargs["on_trajectory_state"]({})
        messages.append({"role": "assistant", "content": "done"})
        return "done"

    _do_chat(monkeypatch, finishes)
    assert json.loads((directory / f"{cli.S.name}.json").read_text(encoding="utf-8"))["turn_open"] is False

    monkeypatch.setattr(cli, "S", cli.Session())

    def crashes(messages, **kwargs):
        kwargs["on_trajectory_state"]({})   # the run saved its progress after some work
        raise RuntimeError("the process died")

    with pytest.raises(RuntimeError):
        _do_chat(monkeypatch, crashes)
    assert json.loads((directory / f"{cli.S.name}.json").read_text(encoding="utf-8"))["turn_open"] is True
