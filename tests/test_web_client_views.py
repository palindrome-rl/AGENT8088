"""Each client (browser tab, phone) has its own viewed chat.

The server used to keep one viewed chat for everyone: opening a chat on a phone
moved the browser to it, and a client that started up was shown whatever chat
another one was on. A client that names itself (X-Agent8088-Client, a
client_id query parameter, or a hello frame) now reads and moves only its own
view. A chat open on two clients is one Session, so neither overwrites the
other's turns. Clients that send no id keep the old shared view.
"""
import asyncio
import json
from collections import OrderedDict

import pytest
from fastapi.testclient import TestClient

from agent8088 import cli, web_server as W

PHONE = {"X-Agent8088-Client": "phone-0001"}
BROWSER = {"X-Agent8088-Client": "browser-0001"}


class _Engine:
    MODEL_NAME = "fake"
    PERMISSION_MODE = "full-auto"
    COMPACTION_THRESHOLD_PCT = 80
    COMPACTION_KEEP_MESSAGES = 6

    def current_rate_limit_status(self, provider):
        return None

    def browser_status(self):
        return None


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "S", cli.Session())
    monkeypatch.setattr(cli, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(W, "_cli", cli)
    monkeypatch.setattr(W, "_VIEWS", OrderedDict())
    client = TestClient(W.app)
    # Two saved chats, made through the legacy (shared) view.
    for name, text in (("chat-a", "a question"), ("chat-b", "b question")):
        assert client.post("/api/sessions/new", json={"name": name}).status_code == 200
        cli.S.messages = [{"role": "user", "content": text}]
        W._save_session(cli, cli.S)
    yield client
    W._running.clear()


def _resume(client, name, headers):
    response = client.post("/api/sessions/resume", json={"name": name}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _history(client, headers=None, **params):
    response = client.get("/api/history", params=params, headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


def test_a_new_client_starts_on_a_new_chat_not_another_one(env):
    # The shared view is on chat-b, with its history.
    history = _history(env, PHONE)
    assert history["name"] == ""
    assert history["messages"] == []


def test_opening_a_chat_on_one_client_does_not_move_another(env):
    _resume(env, "chat-a", BROWSER)
    _resume(env, "chat-b", PHONE)
    assert _history(env, BROWSER)["name"] == "chat-a"
    assert _history(env, PHONE)["name"] == "chat-b"
    # Nor the clients without an id.
    assert cli.S.name == "chat-b"
    _resume(env, "chat-a", PHONE)
    assert cli.S.name == "chat-b"


def test_a_new_chat_on_one_client_does_not_move_another(env):
    _resume(env, "chat-a", BROWSER)
    response = env.post("/api/sessions/new", json={"name": ""}, headers=PHONE)
    assert response.status_code == 200
    assert _history(env, BROWSER)["name"] == "chat-a"
    assert _history(env, PHONE)["session_id"] == response.json()["id"]


def test_status_reports_the_caller_s_own_chat(env, monkeypatch):
    monkeypatch.setattr(W, "_engine", _Engine())
    monkeypatch.setattr(cli, "_active_provider_name", lambda: "fake")
    monkeypatch.setattr(W, "_capability_rows", lambda: [])
    monkeypatch.setattr(W, "_model_served", lambda A: None)
    a_id = _resume(env, "chat-a", BROWSER)
    status = env.get("/api/status", headers=BROWSER).json()
    assert (status["session_name"], status["session_id"]) == ("chat-a", a_id)
    status = env.get("/api/status", headers=PHONE).json()
    assert status["session_name"] == ""


def test_a_chat_can_be_read_by_id_without_opening_it(env):
    b_id = json.loads(cli._session_path("chat-b").read_text(encoding="utf-8"))["id"]
    _resume(env, "chat-a", BROWSER)
    history = _history(env, BROWSER, session_id=b_id)
    assert history["name"] == "chat-b"
    assert history["messages"][0]["content"] == "b question"
    assert _history(env, BROWSER)["name"] == "chat-a"


def test_an_unknown_chat_id_is_not_found(env):
    response = env.get("/api/history", params={"session_id": "f" * 32}, headers=BROWSER)
    assert response.status_code == 404


def test_two_clients_on_one_chat_share_it(env):
    _resume(env, "chat-a", BROWSER)
    _resume(env, "chat-a", PHONE)
    assert W._VIEWS["browser-0001"] is W._VIEWS["phone-0001"]
    # A turn from one client is in the history the other reads.
    W._VIEWS["phone-0001"].messages.append({"role": "assistant", "content": "from the phone"})
    assert _history(env, BROWSER)["messages"][-1]["content"] == "from the phone"


def test_reset_names_its_chat(env):
    a_id = _resume(env, "chat-a", BROWSER)
    _resume(env, "chat-b", PHONE)
    response = env.post("/api/sessions/reset", json={"session_id": a_id}, headers=PHONE)
    assert response.status_code == 200
    assert _history(env, BROWSER)["messages"] == []
    assert _history(env, PHONE)["messages"][0]["content"] == "b question"


def test_rename_reaches_every_viewer(env):
    _resume(env, "chat-a", BROWSER)
    _resume(env, "chat-a", PHONE)
    response = env.patch("/api/sessions/chat-a", json={"new_name": "chat-c"}, headers=PHONE)
    assert response.status_code == 200
    assert _history(env, BROWSER)["name"] == "chat-c"


def test_deleting_a_chat_moves_its_viewers_off_it(env):
    _resume(env, "chat-a", BROWSER)
    _resume(env, "chat-a", PHONE)
    assert env.delete("/api/sessions/chat-a", headers=PHONE).status_code == 200
    assert _history(env, BROWSER)["name"] == ""
    assert _history(env, PHONE)["name"] == ""


def test_the_session_list_marks_the_caller_s_chat(env):
    _resume(env, "chat-a", BROWSER)
    rows = {row["name"]: row["active"] for row in env.get("/api/sessions", headers=BROWSER).json()}
    assert rows == {"chat-a": True, "chat-b": False}


def test_a_malformed_client_id_is_treated_as_no_id(env):
    _resume(env, "chat-a", {"X-Agent8088-Client": "bad id!"})
    assert cli.S.name == "chat-a"
    assert not W._VIEWS


# --- slash commands -----------------------------------------------------------

class _Socket:
    def __init__(self):
        self.events = []

    async def send_json(self, event):
        self.events.append(event)


def _command(command, args, client):
    async def run():
        W._client_id.set(client)
        ws = _Socket()
        await W._handle_command(ws, {"command": command, "args": args}, None, cli)
        return ws.events
    return asyncio.run(run())


def test_new_from_a_client_leaves_another_client_s_chat_alone(env):
    _resume(env, "chat-a", BROWSER)
    _resume(env, "chat-a", PHONE)
    events = _command("new", "chat-c", "phone-0001")
    assert "new session" in events[-1]["result"], events
    assert _history(env, PHONE)["name"] == "chat-c"
    browser = _history(env, BROWSER)
    assert browser["name"] == "chat-a"
    assert browser["messages"][0]["content"] == "a question"
    assert cli.S.name == "chat-b"


def test_resume_from_a_client_joins_a_chat_open_elsewhere(env):
    _resume(env, "chat-a", BROWSER)
    _command("resume", "chat-a", "phone-0001")
    assert W._VIEWS["phone-0001"] is W._VIEWS["browser-0001"]
    a_id = json.loads(cli._session_path("chat-a").read_text(encoding="utf-8"))["id"]
    assert W._VIEWS["phone-0001"].id == a_id
    assert cli.S.name == "chat-b"


def test_a_command_runs_on_the_client_s_chat_and_gives_the_shared_view_back(env):
    _resume(env, "chat-a", PHONE)
    _command("reset", "--yes", "phone-0001")
    # Cleared, then the command itself kept in the chat's transcript.
    assert [m["content"] for m in _history(env, PHONE)["messages"]] == ["/reset --yes"]
    assert cli.S.name == "chat-b"
    assert cli.S.messages[0]["content"] == "b question"


# --- other viewers hear about a finished turn -----------------------------------

def test_other_viewers_of_a_chat_are_told_it_changed(env):
    a_id = _resume(env, "chat-a", BROWSER)
    _resume(env, "chat-a", PHONE)
    _resume(env, "chat-b", {"X-Agent8088-Client": "tablet-0001"})
    browser, phone, tablet = _Socket(), _Socket(), _Socket()
    manager = W._ConnectionManager()
    for ws, client in ((browser, "browser-0001"), (phone, "phone-0001"), (tablet, "tablet-0001")):
        manager.active.append(ws)
        manager.clients[id(ws)] = client
    asyncio.run(manager.notify_viewers(a_id, browser))
    assert phone.events == [{"type": "session_updated", "session_id": a_id}]
    assert browser.events == [] and tablet.events == []
