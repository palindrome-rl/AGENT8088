"""API v1: what clients other than the bundled web UI (the mobile app, through
the mobile bridge) can rely on, and the engine fixes they needed.

- /api/version, and an "api" block in /api/status and the hello reply, name the
  API version and the features this engine supports.
- /api/sessions items carry updated_at in epoch seconds next to the local-time
  "updated" string.
- The answer message carries the verdict as data.
- provider.<name>.temperature=omit sends no temperature.
- .js is served as JavaScript even where the OS registry says otherwise.
"""
import mimetypes
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent8088 import cli, engine as A, web_server as W

PHONE = {"X-Agent8088-Client": "phone-0001"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "S", cli.Session())
    monkeypatch.setattr(cli, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(W, "_cli", cli)
    monkeypatch.setattr(W, "_VIEWS", OrderedDict())
    yield TestClient(W.app)
    W._running.clear()


def test_version_names_the_api_and_its_features(client):
    info = client.get("/api/version").json()
    assert info["version"] == 1
    assert info["engine_version"] == W.ENGINE_VERSION
    assert {"client_id", "session_updated", "verdict", "sessions_updated_at"} <= set(info["features"])


def test_session_list_has_epoch_timestamps(client):
    assert client.post("/api/sessions/new", json={"name": "chat-a"}).status_code == 200
    cli.S.messages = [{"role": "user", "content": "hi"}]
    W._save_session(cli, cli.S)
    items = client.get("/api/sessions").json()
    item = next(i for i in items if i["name"] == "chat-a")
    path = cli.SESSIONS_DIR / "chat-a.json"
    assert item["updated_at"] == pytest.approx(path.stat().st_mtime)
    assert isinstance(item["updated"], str) and item["updated"]


def test_hello_reply_carries_the_api_block(client):
    with client.websocket_connect("/ws", headers=PHONE) as ws:
        ws.send_json({"type": "hello", "client_id": "phone-0001"})
        reply = ws.receive_json()
        while reply.get("type") != "hello":
            reply = ws.receive_json()
    assert reply["client_id"] == "phone-0001"
    assert reply["api"]["version"] == 1


def test_javascript_is_served_as_javascript():
    assert mimetypes.guess_type("index.js")[0] == "text/javascript"
    assert mimetypes.guess_type("style.css")[0] == "text/css"


@pytest.mark.parametrize("raw, expected", [("omit", None), ("OFF", None), ("default", None),
                                           ("0.3", 0.3), ("", 0.8), ("hot", 0.8)])
def test_provider_temperature_can_be_omitted(monkeypatch, raw, expected):
    monkeypatch.setattr(A, "PROVIDERS", {"p": {"temperature": raw}})
    assert A._resolve_temperature("p", 0.8) == expected


def test_omitted_temperature_is_not_sent(monkeypatch):
    sent = {}

    def create(**options):
        sent.update(options)
        message = SimpleNamespace(content="ok", tool_calls=None, reasoning_content=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None)

    monkeypatch.setattr(A, "PROVIDERS", {"p": {"temperature": "omit"}})
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    A._create_completion(fake, [{"role": "user", "content": "hi"}], [], system_prompt="s",
                         temperature=0.8, model_name="m", provider_name="p")
    assert sent["model"] == "m"
    assert "temperature" not in sent


def test_a_finished_answer_records_its_verdict(monkeypatch):
    monkeypatch.setattr(A, "LAST_VERDICT", None)
    trajectory = SimpleNamespace(assurance=lambda: "tested")
    monkeypatch.setattr(A, "_verdict", lambda t, reply="": ("PARTLY VERIFIED", "a part waits for a recheck"))
    A._remember_verdict(trajectory, *A._verdict(trajectory))
    assert A.LAST_VERDICT == {"level": "partly_verified", "reason": "a part waits for a recheck",
                              "assurance": "tested"}


def test_no_trajectory_records_an_empty_verdict(monkeypatch):
    monkeypatch.setattr(A, "LAST_VERDICT", None)
    A._with_task_notes("done", None)
    assert A.LAST_VERDICT == {"level": "", "reason": "", "assurance": ""}
