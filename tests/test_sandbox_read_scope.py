"""Sandboxed commands cannot read other accounts' folders, and a recursive search of a whole drive is refused.

Seen in a test run: for "get my deleted file back" the model ran `find / -iname '*plan*'` over every mounted drive,
listed the Recycle Bin including other Windows accounts' folders, and parsed its metadata files. Nothing was
refused, and most of a 31-minute run went into such scans.
"""
from pathlib import Path

import pytest


@pytest.mark.parametrize("command,root", [
    ("find / -iname '*plan*'", "/"),
    ("find /mnt -name '*.docx' 2>/dev/null", "/mnt"),
    ("find /mnt/e/ -name x", "/mnt/e/"),
    ("Get-ChildItem C:\\ -Recurse -Filter *.docx", "C:\\"),
    ("gci -r C:/ -include plan*", "C:/"),
    ("dir /s C:\\plan*", ""),                 # a pattern under the root, not the root: cmd walks it, see below
    ("dir C:\\ /s /b", "C:\\"),
    ("grep -rl secret /", "/"),
    ("grep -r -l secret /", "/"),
    ("ls -R /", "/"),
    ("du -h /mnt/c", "/mnt/c"),
    ("du -sh /", "/"),
    ("cd /tmp && find / -name a", "/"),
])
def test_whole_drive_searches_are_found(engine, command, root):
    assert engine._whole_drive_scan(command) == root


@pytest.mark.parametrize("command", [
    "find . -name '*.py'",
    "find / -maxdepth 2 -name plan",
    "find /mnt/e/Projects -name plan",
    "Get-ChildItem C:\\ -Depth 1",
    "Get-ChildItem C:\\",                     # not recursive
    "ls -l /",
    "ls -r /",                                # -r reverses order
    "grep -r / src",                          # '/' is the pattern
    "du -sh ~/Downloads",
    "tree -L 2 /",
    "rg TODO .",
    "cat /etc/hosts",
])
def test_other_listings_are_allowed(engine, command):
    assert engine._whole_drive_scan(command) == ""


def test_run_tool_refuses_a_whole_drive_scan(engine, monkeypatch):
    monkeypatch.setattr(engine, "DISPOSABLE_CONTAINER", False)
    monkeypatch.setattr(engine, "PERMISSION_MODE", "full-auto")
    result = engine.run_tool("execute_shell", {"command": "find / -iname '*plan*'"})
    assert result.startswith("Error: A recursive search of the whole of /")
    assert "whole_drive_scan" in result and '"recoverable": true' in result


def _users(tmp_path, monkeypatch, engine, names=("me", "other", "Public", "Default")):
    users = tmp_path / "Users"
    for name in names:
        (users / name).mkdir(parents=True)
    monkeypatch.setattr(engine.Path, "home", classmethod(lambda cls: users / "me"))
    monkeypatch.setattr(engine, "_windows_drive_roots", lambda: [])
    return users


def test_other_accounts_home_folders_are_hidden(engine, tmp_path, monkeypatch):
    users = _users(tmp_path, monkeypatch, engine)
    # tmp_path is not at a drive root, so present Users as one by checking the rule's own condition.
    monkeypatch.setattr(engine.Path, "anchor", property(lambda self: str(tmp_path) if "Users" in str(self) else "/"))
    hidden = engine._other_accounts_paths([users / "me" / "proj"])
    assert {p.name for p in hidden} == {"other"}


def test_a_folder_holding_the_workspace_is_never_hidden(engine, tmp_path, monkeypatch):
    users = _users(tmp_path, monkeypatch, engine)
    monkeypatch.setattr(engine.Path, "anchor", property(lambda self: str(tmp_path) if "Users" in str(self) else "/"))
    assert engine._other_accounts_paths([users / "other" / "shared-project"]) == []


def test_a_home_outside_a_users_folder_hides_nothing(engine, tmp_path, monkeypatch):
    (tmp_path / "etc").mkdir()
    monkeypatch.setattr(engine.Path, "home", classmethod(lambda cls: tmp_path / "root"))
    monkeypatch.setattr(engine, "_windows_drive_roots", lambda: [])
    assert engine._other_accounts_paths([]) == []


def test_other_accounts_recycle_bins_are_hidden(engine, tmp_path, monkeypatch):
    drive = tmp_path / "E"
    for sid in ("S-1-5-21-1-1001", "S-1-5-21-1-1002"):
        (drive / "$Recycle.Bin" / sid).mkdir(parents=True)
    monkeypatch.setattr(engine.Path, "home", classmethod(lambda cls: tmp_path / "root"))
    monkeypatch.setattr(engine, "_windows_drive_roots", lambda: [drive])
    monkeypatch.setattr(engine, "_own_windows_sid", lambda: "S-1-5-21-1-1001")
    assert [p.name for p in engine._other_accounts_paths([])] == ["S-1-5-21-1-1002"]
    monkeypatch.setattr(engine, "_own_windows_sid", lambda: "")
    assert len(engine._other_accounts_paths([])) == 2     # unknown account: hide them all


def test_the_hidden_folders_reach_the_sandbox_settings(engine, tmp_path, monkeypatch):
    secret = tmp_path / "Users" / "other"
    secret.mkdir(parents=True)
    monkeypatch.setattr(engine, "_other_accounts_paths", lambda keep: [secret])
    data = engine._sandbox_settings_data(workspace=tmp_path / "ws", linux_runtime=True)
    assert str(secret.resolve()) in data["filesystem"]["denyRead"]
