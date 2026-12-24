"""Contract tests for API v1, the interface the mobile app and the mobile bridge
are built on (tests/fixtures/mobile_api_v1/contract.json).

A change that removes or renames an endpoint, a reply field or a socket message
field listed there fails here. Adding is always fine; to change the contract
itself, edit contract.json in the same PR and list the change in
docs/api/CHANGELOG.md.
"""
import json
import re
from collections import OrderedDict
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent8088 import cli, web_server as W

FIXTURES = Path(__file__).parent / "fixtures" / "mobile_api_v1"
CONTRACT = json.loads((FIXTURES / "contract.json").read_text(encoding="utf-8"))
SOURCE = Path(W.__file__).read_text(encoding="utf-8")


def _shape(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _routes() -> set[tuple[str, str]]:
    found = set()
    for route in W.app.routes:
        for method in getattr(route, "methods", None) or ():
            found.add((method, _shape(route.path)))
    return found


@pytest.mark.parametrize("method, path", [tuple(e) for e in CONTRACT["endpoints"]],
                         ids=[f"{m} {p}" for m, p in CONTRACT["endpoints"]])
def test_endpoint_is_still_served(method, path):
    assert (method, _shape(path)) in _routes()


def _windows(message_type: str) -> list[str]:
    """The source text after each place a message of this type is built."""
    marker = re.compile(r'["\']type["\']\s*:\s*["\']' + re.escape(message_type) + r'["\']')
    return [SOURCE[m.start():m.start() + 900] for m in marker.finditer(SOURCE)]


@pytest.mark.parametrize("message_type", sorted(CONTRACT["socket_messages"]))
def test_socket_message_is_still_sent_with_its_fields(message_type):
    windows = _windows(message_type)
    assert windows, f"no {message_type!r} message is built in web_server.py any more"
    for field in CONTRACT["socket_messages"][message_type]:
        pattern = re.compile(r'["\']' + re.escape(field) + r'["\']')
        assert any(pattern.search(w) for w in windows), f"{message_type!r} lost its {field!r} field"


def test_every_recorded_message_type_is_in_the_contract():
    frames = json.loads((FIXTURES / "frames.json").read_text(encoding="utf-8"))
    recorded = {f["type"] for f in frames if isinstance(f, dict) and "type" in f}
    assert recorded <= set(CONTRACT["socket_messages"])
    for frame in frames:
        for field in CONTRACT["socket_messages"].get(frame.get("type"), ()):
            assert field in frame, (frame["type"], field)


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
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "S", cli.Session())
    monkeypatch.setattr(cli, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(W, "_cli", cli)
    monkeypatch.setattr(W, "_VIEWS", OrderedDict())
    monkeypatch.setattr(W, "_engine", _Engine())
    monkeypatch.setattr(cli, "_active_provider_name", lambda: "fake")
    monkeypatch.setattr(W, "_capability_rows", lambda: [])
    monkeypatch.setattr(W, "_model_served", lambda A: None)
    yield TestClient(W.app)
    W._running.clear()


def _fields(name: str) -> list[str]:
    return CONTRACT["reply_fields"][name]


def test_reply_fields(client):
    phone = {"X-Agent8088-Client": "phone-0001"}
    created = client.post("/api/sessions/new", json={"name": "chat-a"}, headers=phone)
    assert created.status_code == 200
    assert set(_fields("POST /api/sessions/new")) <= set(created.json())
    cli.S.messages = [{"role": "user", "content": "hi"}]
    W._save_session(cli, cli.S)
    items = client.get("/api/sessions", headers=phone).json()
    assert items and set(_fields("GET /api/sessions item")) <= set(items[0])
    assert set(_fields("GET /api/history")) <= set(client.get("/api/history", headers=phone).json())
    assert set(_fields("GET /api/status")) <= set(client.get("/api/status", headers=phone).json())
    assert set(_fields("GET /api/version")) <= set(client.get("/api/version").json())
