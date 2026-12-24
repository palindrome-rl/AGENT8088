"""The CLI and the web server saving one session file do not drop each other's turns.

They are separate programs and each rewrites the whole file, so with the same
chat open in both, the later save used to win and the other's turns were gone.
Each save now bumps the file's revision; a save that finds a revision it did not
know about is written to a new name ("<name>-2") instead.
"""
import io
import json

import pytest
from rich.console import Console

from agent8088 import cli, web_server as W

_OUT = [None]


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "S", cli.Session())
    directory = tmp_path / "sessions"
    directory.mkdir()
    monkeypatch.setattr(cli, "SESSIONS_DIR", directory)
    monkeypatch.setattr(cli.A, "ACTIVE_PROVIDER", "prov")
    monkeypatch.setattr(cli.A, "MODEL_NAME", "model-a")
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, force_terminal=False, width=300))
    _OUT[0] = out
    return directory


def _load(directory, name):
    return json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))


def _write(directory, name, messages, **extra):
    data = {"version": 2, "id": "a" * 32, "name": name, "messages": messages, **extra}
    (directory / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def _other_program_saves(directory, name, text):
    """What the other program's save leaves: its turn, and the next revision."""
    data = _load(directory, name)
    data["messages"].append({"role": "user", "content": text})
    data["revision"] = data.get("revision", 0) + 1
    (directory / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def _contents(data):
    return [m["content"] for m in data["messages"]]


def test_saves_bump_the_revision(sessions):
    _write(sessions, "work", [])
    cli.cmd_resume("work")
    cli._save_active_session()
    cli._save_active_session()
    assert _load(sessions, "work")["revision"] == 2
    assert not (sessions / "work-2.json").exists()


def test_a_save_after_another_program_saved_goes_to_a_new_name(sessions):
    _write(sessions, "work", [{"role": "user", "content": "start"}], revision=3)
    cli.cmd_resume("work")
    _other_program_saves(sessions, "work", "from the web")
    cli.S.messages.append({"role": "user", "content": "from the cli"})

    cli._save_active_session()

    assert _contents(_load(sessions, "work")) == ["start", "from the web"]
    fork = _load(sessions, "work-2")
    assert _contents(fork) == ["start", "from the cli"]
    assert fork["forked_from"] == "work" and fork["id"] != "a" * 32
    assert cli.S.name == "work-2"
    assert "saved as 'work-2'" in _OUT[0].getvalue()
    # Later saves go on in the copy, without forking again, and keep it marked.
    cli._save_active_session()
    assert not (sessions / "work-3.json").exists()
    assert _load(sessions, "work-2")["forked_from"] == "work"


def test_a_file_from_before_revisions_still_saves(sessions):
    _write(sessions, "legacy", [{"role": "user", "content": "old"}])
    cli.cmd_resume("legacy")
    cli._save_active_session()
    assert _load(sessions, "legacy")["revision"] == 1
    assert not (sessions / "legacy-2.json").exists()


def test_resuming_the_open_chat_again_is_not_a_conflict(sessions):
    _write(sessions, "work", [])
    cli.cmd_resume("work")
    cli._save_active_session()
    cli.cmd_resume("work")      # saves the open chat, then reloads it
    cli._save_active_session()
    assert not (sessions / "work-2.json").exists()


def test_a_chat_that_never_loaded_the_file_is_not_checked(sessions):
    _write(sessions, "fresh", [], revision=5)
    cli.S.name = "fresh"
    cli._save_active_session()
    assert _load(sessions, "fresh")["revision"] == 6


def test_the_web_server_forks_too(sessions, monkeypatch):
    monkeypatch.setattr(cli, "_active_provider_name", lambda: "prov")
    _write(sessions, "shared", [{"role": "user", "content": "start"}], revision=1)
    S = W._load_session(cli, "shared", _load(sessions, "shared"))
    _other_program_saves(sessions, "shared", "from the cli")
    S.messages.append({"role": "user", "content": "from the web"})

    W._save_session(cli, S)

    assert _contents(_load(sessions, "shared")) == ["start", "from the cli"]
    fork = _load(sessions, "shared-2")
    assert _contents(fork) == ["start", "from the web"]
    assert S.name == "shared-2" and S.id == fork["id"] != "a" * 32


def test_the_web_server_keeps_saving_its_own_chat(sessions, monkeypatch):
    monkeypatch.setattr(cli, "_active_provider_name", lambda: "prov")
    _write(sessions, "shared", [], revision=1)
    S = W._load_session(cli, "shared", _load(sessions, "shared"))
    W._save_session(cli, S)
    W._save_session(cli, S)
    data = _load(sessions, "shared")
    assert data["revision"] == 3 and data["id"] == "a" * 32
    assert not (sessions / "shared-2.json").exists()
