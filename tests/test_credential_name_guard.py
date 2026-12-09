"""The protected-file-name rule refuses real file access, not quoted queries, search patterns or commit messages.

Seen in test runs:
- `python3 jqlite.py '.count.key' users.json` (a JSON field) and `grep -n '\\.key' x.py` (a regex) were refused as if
  they read a key file, three times, with "do not look for another way";
- git_commit was refused as "a forbidden shell operation" because its message mentioned `.env`, and the suggested fix
  was to use git_commit;
- told only "forbidden", a model probed which names were blocked and added an override to the user's code.
"""
import pytest


@pytest.mark.parametrize("command", [
    "python3 jqlite.py '.count.key' users.json",
    "jq '.tls.pem' config.json",
    "jq \".items[0].key\" data.json",
    "grep -n '\\.key' x.py",
    "rg 'BEGIN .*PRIVATE KEY' src",
    "grep -rE '\\.(pem|key)$' src",
    "LC_ALL=C grep -c '\\.env\\b' notes.md",
])
def test_quoted_queries_and_patterns_are_not_file_access(engine, command):
    assert not engine._shell_targets_credential_path(command)
    assert not engine._hard_blocked_shell(command)


@pytest.mark.parametrize("command", [
    "cat .env",
    "cat '.env'",
    "cat \".env.local\"",
    "jq '.env.local' x.json",
    "cat server.key",
    "cp server.key /tmp/x",
    "cat ~/.ssh/id_rsa",
    "grep -r API_KEY .env",
    "grep 'API.*' .env",
    "grep 'x' 'server.key'",
    "grep x \"$(cat .env)\"",
    "python -c \"open('.env').read()\"",
    "echo a.pem",
])
def test_real_access_to_protected_names_is_still_refused(engine, command):
    assert engine._hard_blocked_shell(command)


def test_a_quoted_name_that_is_a_real_hidden_file_is_still_refused(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    (tmp_path / ".server.key").write_text("secret", encoding="utf-8")
    assert engine._hard_blocked_shell("cp '.server.key' out.txt")


def test_the_refusal_names_the_rule_and_who_can_allow_it(engine, monkeypatch):
    monkeypatch.setattr(engine, "PERMISSION_MODE", "full-auto")
    result = engine.run_tool("execute_shell", {"command": "cat server.key"})
    assert "treated as a credential" in result
    assert "allowed_sensitive_files" in result
    assert "Do not rename, copy or encode" in result


def test_other_refusals_keep_their_wording(engine, monkeypatch):
    monkeypatch.setattr(engine, "PERMISSION_MODE", "full-auto")
    assert (engine.run_tool("execute_shell", {"command": "rm -rf /"})
            == "Error: This shell operation is forbidden by Agent8088's safety policy.")


def test_a_commit_message_that_mentions_env_is_not_a_shell_command(engine, monkeypatch):
    monkeypatch.setattr(engine, "PERMISSION_MODE", "full-auto")
    ran = []
    monkeypatch.setattr(engine, "_exec_structured_tool",
                        lambda name, args, timeout: ran.append((name, args)) or "[main 1a2b3c4] Add the app")
    result = engine.run_tool("git_commit", {
        "message": "Add the app\n\nLeave .env and server.key out of the commit; they hold secrets."})
    assert "forbidden" not in result
    assert ran and ran[0][0] == "git_commit", result


def test_a_commit_message_that_mentions_curl_is_not_a_web_fetch(engine, monkeypatch):
    monkeypatch.setattr(engine, "PERMISSION_MODE", "full-auto")
    monkeypatch.setattr(engine, "_exec_structured_tool", lambda name, args, timeout: "[main 1a2b3c4] Docs")
    result = engine.run_tool("git_commit", {"message": "Docs: install with curl, then run setup"})
    assert result.startswith("[main 1a2b3c4]"), result


def test_a_shell_commit_is_still_checked_with_its_message(engine, monkeypatch):
    # Only the git_commit tool skips the message: through the shell the same text is a command line.
    monkeypatch.setattr(engine, "PERMISSION_MODE", "full-auto")
    assert engine._hard_blocked_shell("git commit -m x && cat .env")
