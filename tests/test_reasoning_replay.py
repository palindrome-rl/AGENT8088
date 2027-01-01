"""reasoning_replay and native_tool_history: what the model sees of its own earlier replies.

Both are off by default, and then requests are exactly what they were: the reply's text, and results as user messages.
"""
import json
from types import SimpleNamespace as NS

import httpx
import openai
import pytest

REQ = httpx.Request("POST", "http://gpu:8000/v1/chat/completions")
TOOLS = [{"type": "function", "function": {"name": "execute_shell", "description": "run", "parameters": {
    "type": "object", "properties": {"command": {"type": "string"}}}}}]


def _call(name="execute_shell", call_id="abc123xyz", **args):
    return NS(id=call_id, type="function", function=NS(name=name, arguments=json.dumps(args)))


def _reply(content="", calls=None, finish="stop", **extra):
    message = NS(content=content, tool_calls=calls, **extra)
    return NS(choices=[NS(message=message, finish_reason=finish)], usage=None)


class Server:
    """An OpenAI-compatible client that plays back replies and keeps every request it was sent."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **request):
        self.requests.append(json.loads(json.dumps(request, default=str)))
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(request)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def sent(self, index=-1):
        return self.requests[index]["messages"]


@pytest.fixture
def agent(engine, monkeypatch):
    monkeypatch.setitem(engine.PROVIDERS, "vllm", {"base_url": "http://gpu:8000/v1", "native_tools": True})
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "vllm")
    monkeypatch.setattr(engine, "MODEL_NAME", "m")
    monkeypatch.setattr(engine, "PERMISSION_MODE", "full-auto")
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *a: (65536, 4000))
    monkeypatch.setattr(engine, "_PLAIN_HISTORY", set())
    ran = []
    monkeypatch.setattr(engine, "run_tool",
                        lambda name, args, *a, **k: ran.append((name, args)) or f"output of {args.get('command')}")

    def run(replies, messages=None, **kw):
        server = Server(replies)
        monkeypatch.setattr(engine, "client", server)
        messages = messages if messages is not None else [{"role": "user", "content": "what does `date` print here?"}]
        answer = engine.run_agent(messages, tools_def=TOOLS, allowed_tools={"execute_shell"}, max_turns=6, **kw)
        return NS(server=server, messages=messages, answer=answer, ran=ran)

    run.engine, run.patch = engine, monkeypatch
    return run


def _on(agent, reasoning=True, native=False):
    agent.patch.setattr(agent.engine, "REASONING_REPLAY", reasoning)
    agent.patch.setattr(agent.engine, "NATIVE_TOOL_HISTORY", native)


def _two_rounds(**extra):
    return [_reply(calls=[_call(command="date")], finish="tool_calls", **extra), _reply("It prints the date.")]


def test_off_by_default_and_nothing_changes(agent):
    assert agent.engine.REASONING_REPLAY is False and agent.engine.NATIVE_TOOL_HISTORY is False
    run = agent(_two_rounds(reasoning="I should look at the clock."))
    assert run.ran
    for message in run.server.sent(1):
        assert set(message) == {"role", "content"} and message["role"] in ("system", "user", "assistant")
    assert "I should look at the clock" not in json.dumps(run.server.sent(1))
    assert all(set(m) == {"role", "content"} for m in run.messages)


@pytest.mark.parametrize("field", ["reasoning", "reasoning_content"])
def test_reasoning_goes_back_in_the_field_it_came_in(agent, field):
    _on(agent)
    run = agent(_two_rounds(**{field: "I should look at the clock."}))
    reply = next(m for m in run.server.sent(1) if m["role"] == "assistant")
    assert reply[field] == "I should look at the clock."
    assert "clock" not in reply["content"] and "clock" not in run.answer
    assert not any(k.startswith("_") for m in run.server.sent(1) for k in m)


def test_the_field_can_be_set_for_a_provider(agent):
    _on(agent)
    agent.patch.setitem(agent.engine.PROVIDERS["vllm"], "reasoning_replay_field", "reasoning")
    run = agent(_two_rounds(reasoning_content="clock"))
    reply = next(m for m in run.server.sent(1) if m["role"] == "assistant")
    assert reply["reasoning"] == "clock" and "reasoning_content" not in reply


def test_reasoning_inside_the_text_goes_back_inside_the_text(agent):
    _on(agent)
    run = agent([_reply("<think>clock first</think>", calls=[_call(command="date")]), _reply("Done: a date.")])
    reply = next(m for m in run.server.sent(1) if m["role"] == "assistant")
    assert reply["content"].startswith("<think>\nclock first\n</think>\n\n")
    assert "think" not in run.messages[1]["content"]


def test_a_provider_can_turn_it_on_or_off_for_itself(agent):
    agent.patch.setitem(agent.engine.PROVIDERS["vllm"], "reasoning_replay", "1")
    assert "clock" in json.dumps(agent(_two_rounds(reasoning="clock")).server.sent(1))
    _on(agent)
    agent.patch.setitem(agent.engine.PROVIDERS["vllm"], "reasoning_replay", "0")
    assert "clock" not in json.dumps(agent(_two_rounds(reasoning="clock")).server.sent(1))


def test_another_model_does_not_get_the_reasoning(agent):
    _on(agent)
    engine = agent.engine
    history = agent(_two_rounds(reasoning="clock")).messages
    assert "clock" in json.dumps(engine._wire_history(history, "vllm", "m", reasoning=True))
    assert "clock" not in json.dumps(engine._wire_history(history, "vllm", "other", reasoning=True))


def test_cut_off_reasoning_is_not_replayed(agent):
    _on(agent)
    agent.patch.setattr(agent.engine, "CUTOFF_KEEP_REASONING", False)
    run = agent([_reply("", finish="length", reasoning="going round in circles"), *_two_rounds(reasoning="clock")])
    assert "going round in circles" not in json.dumps(run.server.sent())
    assert "clock" in json.dumps(run.server.sent())


def test_replayed_reasoning_counts_towards_the_context(engine):
    plain = [{"role": "assistant", "content": "x" * 100}]
    kept = [{"role": "assistant", "content": "x" * 100, "_wire": {"reasoning": "y" * 900, "model": "vllm:m"}}]
    assert engine._estimate_context_chars(kept) - engine._estimate_context_chars(plain) == 900


def test_shrinking_the_history_drops_old_reasoning(engine):
    history = [{"role": "assistant", "content": "a", "_wire": {"reasoning": "y" * 900, "model": "vllm:m"}}
               for _ in range(4)]
    assert engine._drop_old_tool_output(history, keep=2) == 2
    assert ["_wire" in m for m in history] == [False, False, True, True]


# --- tool calls and results in the provider's own format


def test_calls_and_results_use_the_provider_format(agent):
    _on(agent, reasoning=True, native=True)
    run = agent([_reply("Looking.", calls=[_call(command="date"), _call(call_id="second456", command="pwd")],
                        reasoning="clock"), _reply("It prints the date.")])
    _, user, reply, first, second = run.server.sent(1)[:5]
    assert user["role"] == "user"
    assert reply["content"] == "Looking." and reply["reasoning"] == "clock"
    assert [(c["id"], c["type"], c["function"]["name"]) for c in reply["tool_calls"]] == [
        ("abc123xyz", "function", "execute_shell"), ("second456", "function", "execute_shell")]
    assert json.loads(reply["tool_calls"][1]["function"]["arguments"]) == {"command": "pwd"}
    assert (first["role"], first["tool_call_id"]) == ("tool", "abc123xyz")
    assert first["content"].startswith("output of date")
    assert (second["role"], second["tool_call_id"]) == ("tool", "second456")
    assert second["content"].startswith("output of pwd")
    assert "FUNCTION" not in json.dumps(run.server.sent(1)[1:])
    # The stored history stays text, which is what the rest of the loop reads.
    assert "✿FUNCTION✿: execute_shell" in run.messages[1]["content"]
    assert run.messages[2]["content"].startswith("Tool result (execute_shell):")


def test_the_two_settings_are_independent(agent):
    _on(agent, reasoning=False, native=True)
    sent = agent(_two_rounds(reasoning="clock")).server.sent(1)
    assert "clock" not in json.dumps(sent) and any(m["role"] == "tool" for m in sent)
    _on(agent, reasoning=True, native=False)
    sent = agent(_two_rounds(reasoning="clock")).server.sent(1)
    assert "clock" in json.dumps(sent) and not any(m["role"] == "tool" or "tool_calls" in m for m in sent)


def _paired(messages):
    """Every call is followed at once by exactly one tool message for it, and no tool message stands alone."""
    index = 0
    while index < len(messages):
        calls = [c["id"] for c in messages[index].get("tool_calls") or []]
        answers = [m.get("tool_call_id") for m in messages[index + 1:index + 1 + len(calls)]]
        assert answers == calls
        index += 1 + len(calls)
        if index < len(messages):
            assert messages[index]["role"] != "tool"
    return True


def _stored(engine, *ids, results=()):
    """A reply with these calls, as the loop stores it, and its results."""
    return [{"role": "assistant", "content": "✿FUNCTION✿: execute_shell ✿ARGS✿: {}",
             "_wire": {"model": "vllm:m", "text": "", "calls": [
                 {"id": i, "name": "execute_shell", "arguments": "{}"} for i in ids]}},
            *({"role": "user", "content": f"Tool result (execute_shell):\n{i}", "_call_id": i} for i in results)]


def test_a_call_without_a_result_still_gets_an_answer(engine):
    sent = engine._wire_history(_stored(engine, "a", "b", results=("b",)), "vllm", "m", native=True)
    assert _paired(sent)
    assert sent[1]["content"] == "No result was recorded for this call." and sent[2]["content"] == "b"


def test_a_result_whose_call_was_summarised_away_stays_text(engine):
    history = [{"role": "system", "content": "Conversation summary:\ns"}, *_stored(engine, "a", results=("a",))[1:],
               *_stored(engine, "b", results=("b",))]
    sent = engine._wire_history(history, "vllm", "m", native=True)
    assert _paired(sent)
    assert sent[1] == {"role": "user", "content": "Tool result (execute_shell):\na"}


def test_notes_from_the_loop_stay_with_the_results_and_the_persons_message_does_not(engine):
    history = [*_stored(engine, "a", results=("a",)), engine._harness_turn("check the output"),
               {"role": "user", "content": "now something else"}]
    sent = engine._wire_history(history, "vllm", "m", native=True)
    assert _paired(sent)
    assert sent[1]["content"] == "a\n\n[agent8088] check the output"
    assert sent[2] == {"role": "user", "content": "now something else"}


def test_an_image_result_follows_as_a_user_message(engine):
    picture = [{"type": "text", "text": "Tool result (view_image):"},
               {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]
    history = [*_stored(engine, "a"), {"role": "user", "content": picture, "_call_id": "a"}]
    sent = engine._wire_history(history, "vllm", "m", native=True)
    assert _paired(sent)
    assert sent[2] == {"role": "user", "content": picture}


@pytest.mark.parametrize("message", [
    _reply(calls=[NS(id="x1", function=NS(name="execute_shell", arguments='{"command": '))]).choices[0].message,
    _reply('✿FUNCTION✿: execute_shell ✿ARGS✿: {"command": "ls"}').choices[0].message,
])
def test_unreadable_arguments_and_calls_written_as_text_stay_text(engine, monkeypatch, message):
    monkeypatch.setattr(engine, "NATIVE_TOOL_HISTORY", True)
    calls = [{"name": "execute_shell", "arguments": {}}]
    assert engine._wire_record(message, None, calls, "vllm", "m") == {}
    assert "_id" not in calls[0]


def test_ids_that_repeat_in_every_reply_are_replaced(engine, monkeypatch):
    monkeypatch.setattr(engine, "NATIVE_TOOL_HISTORY", True)
    seen = set()
    for _ in range(2):
        message = _reply(calls=[_call(call_id="call_0", command="ls")]).choices[0].message
        calls = [{"name": "execute_shell", "arguments": {"command": "ls"}}]
        seen.add(engine._wire_record(message, None, calls, "vllm", "m")["calls"][0]["id"])
    assert len(seen) == 2 and "call_0" not in seen


def test_a_request_without_tools_sends_calls_as_text(engine, monkeypatch):
    monkeypatch.setitem(engine.PROVIDERS, "vllm", {"native_tools": True})
    monkeypatch.setattr(engine, "NATIVE_TOOL_HISTORY", True)
    assert engine._history_options(TOOLS, "vllm")["native"] is True
    assert engine._history_options([], "vllm")["native"] is False


def test_reasoning_is_not_sent_through_litellm(engine, monkeypatch):
    monkeypatch.setattr(engine, "REASONING_REPLAY", True)
    monkeypatch.setitem(engine.PROVIDERS, "claude", {"native_tools": True, "api_mode": "litellm"})
    assert engine._history_options(TOOLS, "claude")["reasoning"] is False
    message = _reply("hi", reasoning="clock").choices[0].message
    assert engine._wire_record(message, None, [], "claude", "m") == {}      # nor kept and counted for nothing


def _bad_request(text):
    return openai.BadRequestError(text, response=httpx.Response(400, request=REQ), body=None)


def test_a_provider_that_refuses_it_gets_plain_text_from_then_on(agent):
    _on(agent, reasoning=True, native=True)
    refusal = _bad_request("messages[2]: extra inputs are not permitted")
    run = agent([_two_rounds(reasoning="clock")[0], refusal, _reply(calls=[_call(command="pwd")], reasoning="again"),
                 _reply("Done.")])
    assert any("tool_calls" in m for m in run.server.sent(1))
    for index in (2, 3):
        assert all(set(m) == {"role", "content"} for m in run.server.sent(index))
    assert len(run.server.requests) == 4


def test_another_bad_request_is_reported_as_it_was(agent):
    _on(agent, reasoning=True)
    engine = agent.engine
    server = Server([_bad_request("the first problem"), _bad_request("the second problem")])
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "x",
                                                  "_wire": {"reasoning": "r", "field": "reasoning", "model": "vllm:m"}}]
    with pytest.raises(openai.BadRequestError, match="the first problem"):
        engine.create_completion(server, history, TOOLS, provider_name="vllm", model_name="m")
    assert not engine._PLAIN_HISTORY


def test_streamed_reasoning_keeps_its_field(agent):
    _on(agent, reasoning=True, native=True)

    def chunk(finish=None, **delta):
        return NS(choices=[NS(delta=NS(**{"content": None, "tool_calls": None, **delta}), finish_reason=finish)],
                  usage=None)

    def stream(*chunks):
        return lambda request: iter(chunks)

    call = NS(index=0, id="abc123xyz", function=NS(name="execute_shell", arguments='{"command": "date"}'))
    run = agent([stream(chunk(reasoning="look at "), chunk(reasoning="the clock"), chunk(tool_calls=[call]),
                        chunk("tool_calls")),
                 stream(chunk(content="A date."), chunk("stop"))], on_token=lambda *a: None)
    reply = next(m for m in run.server.sent(1) if m["role"] == "assistant")
    assert reply["reasoning"] == "look at the clock" and reply["tool_calls"][0]["id"] == "abc123xyz"


def test_the_web_history_does_not_show_the_kept_keys():
    from agent8088 import web_server
    shown = web_server._history_message({"role": "assistant", "content": "hi", "_wire": {"reasoning": "secret plan"},
                                         "_call_id": "a"})
    assert shown == {"role": "assistant", "content": "hi"}
