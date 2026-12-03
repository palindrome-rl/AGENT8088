"""execute_shell declares its per-call `timeout`, and the first timeout says it can be raised.

The argument was accepted but not in the tool's schema, so a model learnt of it only from the note after several
timeouts in one turn. In long runs a slow install or build was then restarted in the background and polled turn
after turn. Declaring it lets the model set a longer limit up front; the first timeout names it too.
"""
import pytest


@pytest.fixture
def blockers(engine, monkeypatch):
    monkeypatch.setattr(engine, "_turn_blocker_counts", {})
    monkeypatch.setattr(engine, "MAX_TOOL_TIMEOUT_SECONDS", 1200)
    return engine


def _shell_schema(engine):
    tools = engine.build_tools_def({"execute_shell": engine.TOOL_SPECS["execute_shell"]})
    return tools[0]["function"]["parameters"]


def test_the_schema_declares_an_optional_integer_timeout(engine):
    params = _shell_schema(engine)
    assert params["properties"]["timeout"] == {"type": "integer"}
    assert params["required"] == ["command"]
    assert "pass timeout in seconds" in engine.TOOL_SPECS["execute_shell"]["description"]


def test_the_tool_default_is_unchanged(engine):
    assert engine.TOOL_SPECS["execute_shell"]["timeout"] == 60


def test_a_timeout_argument_is_not_refused(engine):
    spec = engine.TOOL_SPECS["execute_shell"]
    assert engine._validate_tool_args("execute_shell", spec, {"command": "ls", "timeout": 300}) == ""


@pytest.mark.parametrize("value, seconds", [(300, 300), ("300", 300), (300.0, 300), (" 45 ", 45), ("2.9", 2)])
def test_numeric_timeouts_count(engine, value, seconds):
    assert engine._timeout_seconds(value) == seconds


@pytest.mark.parametrize("value", ["soon", "", None, True, 0, -5, 0.5, "nan", "inf"])
def test_anything_else_keeps_the_default(engine, value):
    assert engine._timeout_seconds(value) is None


def test_the_first_timeout_names_the_argument_and_the_ceiling(blockers):
    hint = blockers._shell_timeout_hint("Command timed out after 60s. Last output:\nnpm WARN ...")
    assert "larger timeout" in hint and "up to 1200" in hint
    assert hint.startswith("\n" + blockers._HARNESS_PREFIX)


def test_a_timeout_at_the_ceiling_says_so_instead(blockers):
    hint = blockers._shell_timeout_hint("Command timed out after 1200s.")
    assert "1200s is the most one command may run here" in hint
    assert "larger timeout" not in hint


def test_other_output_gets_no_hint(blockers):
    assert blockers._shell_timeout_hint("Command exited with status 1") == ""


def test_run_tool_adds_the_hint_until_the_repeated_timeout_note_takes_over(blockers, monkeypatch):
    monkeypatch.setattr(blockers, "_run_tool", lambda *a, **k: "Command timed out after 60s.")
    results = [blockers.run_tool("execute_shell", {"command": "npm install"}) for _ in range(3)]
    assert all("larger timeout" in r for r in results[:2])
    assert "larger timeout" not in results[2]
    assert "max_tool_timeout_seconds" in results[2]


@pytest.mark.parametrize("command", [
    "python3 -m http.server 8000", "cd game && npm run dev", "npm start", "pnpm dev", "npx vite --port 5173",
    "npx serve .", "live-server", "nodemon app.js", "uvicorn main:app", "flask run", "python manage.py runserver",
    "php -S localhost:8000", "npx tsc --watch", "node server.js", "yarn preview",
])
def test_a_server_is_pointed_at_service_start_not_a_longer_timeout(blockers, command):
    hint = blockers._shell_timeout_hint("Command timed out after 60s.", command)
    assert "service_start" in hint and "larger timeout only waits longer" in hint
    assert "up to 1200" not in hint


@pytest.mark.parametrize("command", [
    "npm install", "npm ci && npm run build", "npm test", "pip install -r requirements.txt", "make -j8",
    "python3 -m pytest -q", "cargo build --release", "python serve_report.py", "grep -r observe src",
])
def test_builds_installs_and_tests_get_the_longer_timeout_hint(blockers, command):
    hint = blockers._shell_timeout_hint("Command timed out after 60s.", command)
    assert "larger timeout in seconds, up to 1200" in hint and "service_start" not in hint


def test_run_tool_passes_the_command_to_the_hint(blockers, monkeypatch):
    monkeypatch.setattr(blockers, "_run_tool", lambda *a, **k: "Command timed out after 60s.")
    assert "service_start" in blockers.run_tool("execute_shell", {"command": "npm run dev"})


def test_the_description_sends_servers_to_service_start(engine):
    assert "A server or watcher never finishes" in engine.TOOL_SPECS["execute_shell"]["description"]


def test_other_shell_tools_get_no_hint(blockers, monkeypatch):
    monkeypatch.setattr(blockers, "_run_tool", lambda *a, **k: "Command timed out after 120s.")
    assert "larger timeout" not in blockers.run_tool("git_clone", {"url": "x", "directory": "y"})
