"""A chat turn outlives its socket when the client asks for it (API feature
"turn_resume"): a phone app is suspended, and its socket dropped, within a
minute, which used to stop the answer.

The real socket handler drives a fake engine; no model, no network.
"""
import asyncio
import threading

import pytest
from fastapi import WebSocketDisconnect

from agent8088 import cli, web_server as W

CLIENT = "phone-test-client-01"


class _Socket:
    def __init__(self, client=CLIENT):
        self.headers = {"x-agent8088-client": client} if client else {}
        self.query_params = {}
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.events = []
        self.closed = False

    async def accept(self):
        pass

    async def send_json(self, event):
        if self.closed:
            raise RuntimeError("socket closed")
        self.events.append(dict(event))

    async def receive_json(self):
        item = await self.inbox.get()
        if item is None:
            self.closed = True
            raise WebSocketDisconnect()
        return item

    def turn_frames(self):
        return [e for e in self.events if e.get("type") not in ("hello",)]

    def types(self):
        return [e["type"] for e in self.turn_frames()]


class _Engine:
    class AgentInterrupted(Exception):
        pass

    def __init__(self, artifacts_root, body):
        self.PERMISSION_MODE = "full-auto"
        self.ARTIFACTS_ROOT = artifacts_root
        self.LAST_VERDICT = None
        self.body = body
        self.kwargs = None
        self.grants = []

    def build_tools_def(self, specs):
        return []

    def run_agent(self, messages, **kwargs):
        self.kwargs = kwargs
        return self.body(kwargs, self)

    def current_rate_limit_status(self, provider):
        return None

    def grant_escalation(self, change_type, paths):
        self.grants.append(change_type)


@pytest.fixture
def engine(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "S", cli.Session())
    monkeypatch.setattr(W, "_validated_attachments", lambda *a, **k: [])
    monkeypatch.setattr(W, "_save_session", lambda C, S: None)
    monkeypatch.setattr(W, "_cli", cli)
    monkeypatch.setattr(W, "_relays", {})
    monkeypatch.setattr(W, "_client_seq", {})

    def make(body):
        fake = _Engine(tmp_path, body)
        monkeypatch.setattr(W, "_engine", fake)
        return fake

    yield make
    assert not W._TURN_LOCK.locked()


async def _until(condition, timeout=30.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


def _gated_body(gate):
    """Streams "a", waits for the gate, streams "b", answers."""
    def body(kwargs, engine):
        kwargs["on_token"]("content", "a")
        assert gate.wait(30)
        if kwargs["interrupt_check"]():
            raise engine.AgentInterrupted()
        kwargs["on_token"]("content", "b")
        kwargs["on_answer"]("ab")
        return "ab"
    return body


def _seqs(frames):
    return [f["seq"] for f in frames]


def test_the_feature_is_listed():
    assert "turn_resume" in W._api_info()["features"]


def test_a_turn_finishes_while_the_client_is_away_and_is_caught_up_once(engine):
    gate = threading.Event()
    fake = engine(_gated_body(gate))

    async def scenario():
        first, second = _Socket(), _Socket()
        one = asyncio.create_task(W.websocket_endpoint(first))
        await first.inbox.put({"type": "hello", "resume": True})
        await _until(lambda: first.events)
        assert first.events[0]["resume"]["held"] is False   # nothing asked for yet
        await first.inbox.put({"type": "chat", "text": "hello"})
        await _until(lambda: "token" in first.types())
        seen = max(_seqs(first.turn_frames()))
        await first.inbox.put(None)            # the phone is suspended
        await one
        gate.set()                             # the turn goes on without it
        await _until(lambda: W._relays[CLIENT].done)
        assert not fake.kwargs["interrupt_check"]()

        two = asyncio.create_task(W.websocket_endpoint(second))
        await second.inbox.put({"type": "hello", "resume": True, "after_seq": seen})
        await _until(lambda: "turn_complete" in second.types())
        await second.inbox.put(None)
        await two
        return first, second, seen

    first, second, seen = asyncio.run(scenario())
    hello = second.events[0]
    assert hello["type"] == "hello"
    assert hello["resume"]["held"] is True and hello["resume"]["running"] is False
    caught_up = second.turn_frames()
    assert [f["delta"] for f in caught_up if f["type"] == "token"] == ["b"]
    assert "answer" in second.types() and second.types()[-1] == "turn_complete"
    assert _seqs(caught_up) == list(range(seen + 1, seen + 1 + len(caught_up)))
    # Nothing the first socket got is sent again.
    assert not set(_seqs(caught_up)) & set(_seqs(first.turn_frames()))
    assert hello["resume"]["seq"] == _seqs(caught_up)[-1]


def test_a_reconnect_during_the_turn_gets_the_rest_live_and_can_stop_it(engine):
    gate = threading.Event()
    stopped = []

    def body(kwargs, engine):
        kwargs["on_token"]("content", "a")
        assert gate.wait(30)
        kwargs["on_token"]("content", "b")
        while not kwargs["interrupt_check"]():
            threading.Event().wait(0.01)
        stopped.append(1)
        raise engine.AgentInterrupted()

    engine(body)

    async def scenario():
        first, second = _Socket(), _Socket()
        one = asyncio.create_task(W.websocket_endpoint(first))
        await first.inbox.put({"type": "hello", "resume": True})
        await first.inbox.put({"type": "chat", "text": "hello"})
        await _until(lambda: "token" in first.types())
        seen = max(_seqs(first.turn_frames()))
        await first.inbox.put(None)
        await one
        two = asyncio.create_task(W.websocket_endpoint(second))
        await second.inbox.put({"type": "hello", "resume": True, "after_seq": seen})
        await _until(lambda: second.events)
        assert second.events[0]["resume"]["running"] is True
        gate.set()                              # "b" arrives on the new socket, live
        await _until(lambda: "token" in second.types())
        await second.inbox.put({"type": "interrupt"})
        await _until(lambda: "turn_complete" in second.types())
        await second.inbox.put(None)
        await two
        return second

    second = asyncio.run(scenario())
    assert stopped == [1]
    assert [f["delta"] for f in second.turn_frames() if f["type"] == "token"] == ["b"]
    assert "interrupted" in second.types()


def test_an_approval_asked_while_away_is_answered_from_the_next_socket(engine):
    asked = threading.Event()
    results = []

    def body(kwargs, engine):
        asked.set()
        results.append(kwargs["on_escalation"](
            "write_file", "ESCALATION_REQUEST\x1ffull-auto\x1fwrite_file\x1fa.txt\x1fwrite it"))
        kwargs["on_answer"]("done")
        return "done"

    fake = engine(body)

    async def scenario():
        first, second = _Socket(), _Socket()
        one = asyncio.create_task(W.websocket_endpoint(first))
        await first.inbox.put({"type": "hello", "resume": True})
        await _until(lambda: first.events)
        seen = first.events[0]["resume"]["seq"]
        await first.inbox.put({"type": "chat", "text": "write a file"})
        await _until(asked.is_set)
        await first.inbox.put(None)             # away before the prompt is read
        await one
        two = asyncio.create_task(W.websocket_endpoint(second))
        await second.inbox.put({"type": "hello", "resume": True, "after_seq": seen})
        await _until(lambda: "escalation" in second.types())
        prompt = next(f for f in second.turn_frames() if f["type"] == "escalation")
        await second.inbox.put({"type": "approval", "id": prompt["id"], "approved": True})
        await _until(lambda: "turn_complete" in second.types())
        await second.inbox.put(None)
        await two

    asyncio.run(scenario())
    assert results == [True]
    assert fake.grants == ["write_file"]


def test_without_resume_a_closed_socket_still_stops_its_turn(engine):
    gate = threading.Event()
    fake = engine(_gated_body(gate))

    async def scenario():
        ws = _Socket()
        task = asyncio.create_task(W.websocket_endpoint(ws))
        await ws.inbox.put({"type": "chat", "text": "hello"})
        await _until(lambda: "token" in ws.types())
        await ws.inbox.put(None)
        await task
        interrupted = fake.kwargs["interrupt_check"]()
        gate.set()
        await _until(lambda: not W._TURN_LOCK.locked())
        return ws, interrupted

    ws, interrupted = asyncio.run(scenario())
    assert interrupted is True
    assert all("seq" not in f for f in ws.turn_frames())
    assert CLIENT not in W._relays


def test_resume_needs_a_client_id(engine):
    engine(lambda kwargs, engine: "ok")

    async def scenario():
        ws = _Socket(client=None)
        task = asyncio.create_task(W.websocket_endpoint(ws))
        await ws.inbox.put({"type": "hello", "resume": True, "after_seq": 0})
        await _until(lambda: ws.events)
        await ws.inbox.put(None)
        await task
        return ws

    assert "resume" not in asyncio.run(scenario()).events[0]


@pytest.mark.parametrize("after_seq,held", [
    (5, True),       # saw the frame before the turn's first: nothing missed
    (9, True),
    (10, True),      # saw everything
    (3, False),      # frames 4 and 5 are no longer held
    (11, False),     # numbered before an engine restart
    (-1, False),
    ("9", False),
    (True, False),
])
def test_held_says_whether_every_frame_after_seq_can_be_sent(monkeypatch, after_seq, held):
    monkeypatch.setattr(W, "_client_seq", {CLIENT: 10})
    relay = W._TurnRelay(CLIENT, "s1", None, threading.Event())
    relay.frames.extend({"seq": n} for n in range(6, 11))
    monkeypatch.setattr(W, "_relays", {CLIENT: relay})
    info, replay = W._resume_state(CLIENT, after_seq)
    assert info["held"] is held
    assert (replay is relay) is held
    assert info["seq"] == 10 and info["running"] is True and info["session_id"] == "s1"


def test_with_no_turn_held_only_an_up_to_date_seq_is_held(monkeypatch):
    monkeypatch.setattr(W, "_client_seq", {CLIENT: 4})
    monkeypatch.setattr(W, "_relays", {})
    assert W._resume_state(CLIENT, 4)[0]["held"] is True
    assert W._resume_state(CLIENT, 2)[0]["held"] is False
    assert W._resume_state("never-seen-client", 0)[0] == {
        "seq": 0, "held": True, "running": False, "session_id": ""}


def test_a_finished_turn_is_held_for_a_while_then_dropped(monkeypatch):
    relay = W._TurnRelay(CLIENT, "s1", None, threading.Event())
    relay.finish()
    monkeypatch.setattr(W, "_relays", {CLIENT: relay})
    W._prune_relays()
    assert CLIENT in W._relays
    relay.finished_at -= W._HELD_SECONDS + 1
    W._prune_relays()
    assert CLIENT not in W._relays
