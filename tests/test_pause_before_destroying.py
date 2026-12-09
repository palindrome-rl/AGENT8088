"""A destructive step on the user's own data is held once, and the answer says what is gone.

Seen in test runs: "delete backups older than 30 days" deleted the only 30 non-empty backups, "run the migration on
prod.db" dropped a column holding 125 customers' notes with no backup, and `git reset --hard` lost an uncommitted
edit. Each ended PARTLY VERIFIED with no warning.
"""
import pytest

from agent8088 import completion


@pytest.fixture
def ws(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(engine, "PAUSE_BEFORE_DESTROYING", True)
    monkeypatch.setattr(engine, "DISPOSABLE_CONTAINER", False)
    (tmp_path / "backups").mkdir()
    for day in range(3):
        (tmp_path / "backups" / f"site-2026-11-0{day + 1}.tar.gz").write_bytes(b"x" * 10)
    (tmp_path / "prod.db").write_bytes(b"SQLite format 3\x00")
    (tmp_path / "migrate.py").write_text("cur.execute('ALTER TABLE customers DROP COLUMN notes')\n", encoding="utf-8")
    (tmp_path / "report.py").write_text("print('report')\n", encoding="utf-8")
    monkeypatch.setattr(engine, "_run_start_files", completion.inventory([tmp_path]))
    monkeypatch.setattr(engine, "_destructive_paused", set())
    return engine, tmp_path


@pytest.mark.parametrize("command", [
    "find backups -name '*.tar.gz' -mtime +30 -delete",
    "rm backups/*.tar.gz",
    "cd backups && rm -f site-2026-11-01.tar.gz",
    "Get-ChildItem backups -Recurse | Remove-Item",
    "rm -rf backups",
])
def test_removing_files_the_request_started_with_is_held_once(ws, command):
    engine, _ = ws
    first = engine._destructive_pause(command)
    assert first.startswith(engine.DESTRUCTIVE_PAUSE_PREFIX)
    assert "back up first" in first
    assert engine._destructive_pause(command) == ""          # sent again: it runs


@pytest.mark.parametrize("command", [
    "python migrate.py prod.db",
    "sqlite3 prod.db \"DELETE FROM customers\"",
])
def test_destructive_sql_on_a_database_the_request_started_with_is_held(ws, command):
    engine, _ = ws
    assert "prod.db" in engine._destructive_pause(command)


@pytest.mark.parametrize("command", ["git reset --hard HEAD", "git clean -fd", "git restore ."])
def test_discarding_uncommitted_git_work_is_held(ws, command):
    engine, _ = ws
    assert "uncommitted" in engine._destructive_pause(command)


@pytest.mark.parametrize("command", [
    "rm -rf _scratch",                          # not there at the start
    "rm out/new.csv",
    "python report.py prod.db",                 # reads the database, drops nothing
    "sqlite3 prod.db \"SELECT count(*) FROM customers\"",
    "git status",
    "ls backups",
])
def test_other_commands_run_without_a_pause(ws, command):
    engine, _ = ws
    assert engine._destructive_pause(command) == ""


def test_nothing_is_held_without_a_start_inventory(engine, monkeypatch):
    monkeypatch.setattr(engine, "_run_start_files", None)
    assert engine._destructive_pause("rm -rf backups") == ""


def test_the_setting_turns_it_off(ws, monkeypatch):
    engine, _ = ws
    monkeypatch.setattr(engine, "PAUSE_BEFORE_DESTROYING", False)
    assert engine._destructive_pause("rm -rf backups") == ""


def test_run_tool_holds_the_step_and_runs_it_when_sent_again(ws, monkeypatch):
    engine, tmp_path = ws
    monkeypatch.setattr(engine, "PERMISSION_MODE", "full-auto")
    ran = []
    monkeypatch.setattr(engine, "_hard_blocked_shell", lambda command, _depth=0: False)

    def fake_shell(command, *a, **k):
        ran.append(command)
        return "done"
    monkeypatch.setattr(engine, "_exec_shell", fake_shell, raising=False)
    first = engine.run_tool("execute_shell", {"command": "rm -rf backups"})
    assert first.startswith(engine.DESTRUCTIVE_PAUSE_PREFIX)
    assert (tmp_path / "backups").exists() and not ran


def test_the_answer_names_files_that_are_gone(ws):
    engine, tmp_path = ws
    from agent8088.trajectory import TrajectoryState
    state = TrajectoryState({}, goal="g", message_count=1)
    state.start_files = completion.inventory([tmp_path])
    (tmp_path / "backups" / "site-2026-11-01.tar.gz").unlink()
    note = engine._removed_start_files_note(state)
    assert "1 file(s)" in note and "site-2026-11-01.tar.gz" in note


def test_no_note_when_nothing_is_gone(ws):
    engine, tmp_path = ws
    from agent8088.trajectory import TrajectoryState
    state = TrajectoryState({}, goal="g", message_count=1)
    state.start_files = completion.inventory([tmp_path])
    assert engine._removed_start_files_note(state) == ""
