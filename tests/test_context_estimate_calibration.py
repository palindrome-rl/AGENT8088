"""The estimate that decides when to compact and how large a reply may be is raised to the server's own prompt-token count
for the previous request, never lowered, and unchanged when the server reported nothing."""
from types import SimpleNamespace


def _messages(chars=8000):
    return [{"role": "user", "content": "x" * chars}]


def _response(prompt_tokens):
    return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=prompt_tokens))


def _record(engine, messages, system, prompt_tokens, provider="p", model="m"):
    engine.PROMPT_CALIBRATION.clear()
    engine._record_prompt_calibration(messages, system, _response(prompt_tokens), provider, model)


def _tokens(engine, messages, system="", tools=None, provider="p", model="m"):
    return engine._request_context_tokens(messages, system, tools, provider, model)


def test_without_a_reported_count_the_character_estimate_is_used(engine):
    engine.PROMPT_CALIBRATION.clear()
    messages = _messages()
    assert _tokens(engine, messages) == engine._estimate_tokens(engine._estimate_context_chars(messages, ""))


def test_a_higher_server_count_raises_the_estimate(engine):
    messages = _messages(8000)                      # about 2,000 tokens by characters
    _record(engine, messages, "", 2600)             # the server counted 30% more
    assert _tokens(engine, messages) == 2600
    messages[0]["content"] += "y" * 400             # 100 more tokens by characters, added after the call
    assert _tokens(engine, messages) == 2600 + 100


def test_a_lower_server_count_never_lowers_the_estimate(engine):
    messages = _messages(8000)
    plain = engine._estimate_tokens(engine._estimate_context_chars(messages, ""))
    _record(engine, messages, "", plain // 2)
    assert _tokens(engine, messages) == plain


def test_a_count_from_another_conversation_or_model_is_ignored(engine):
    messages = _messages(8000)
    plain = engine._estimate_tokens(engine._estimate_context_chars(messages, ""))
    _record(engine, messages, "", 5000)
    assert _tokens(engine, _messages(8000)) == plain                    # another message list
    assert _tokens(engine, messages, model="other-model") == plain
    assert _tokens(engine, messages, provider="other-provider") == plain
    assert _tokens(engine, messages) == 5000


def test_the_servers_count_is_not_added_to_the_tool_schemas_again(engine, monkeypatch):
    messages = _messages(8000)
    monkeypatch.setattr(engine, "_sent_tool_schema_chars", lambda tools, provider="": 4000)
    _record(engine, messages, "", 3500)             # the real count already includes the schemas
    plain = engine._estimate_tokens(8000 + 4000)    # 3,000
    assert _tokens(engine, messages, tools=[{"x": 1}]) == 3500 != 3500 + 1000
    _record(engine, messages, "", 2000)             # below the plain estimate with schemas: the plain one stays
    assert _tokens(engine, messages, tools=[{"x": 1}]) == plain


def test_after_a_compaction_the_real_ratio_scales_the_smaller_conversation(engine):
    messages = _messages(12000)
    _record(engine, messages, "", 4800)             # 0.4 tokens a character, against 0.25 by the estimate
    messages[0]["content"] = "x" * 6000             # the conversation shrank to half
    assert _tokens(engine, messages) == 2400


def test_turning_it_off_leaves_the_character_estimate(engine, monkeypatch):
    messages = _messages(8000)
    _record(engine, messages, "", 5000)
    monkeypatch.setattr(engine, "CALIBRATE_CONTEXT_ESTIMATE", False)
    assert _tokens(engine, messages) == engine._estimate_tokens(8000)


def test_a_response_without_usage_records_nothing(engine):
    engine.PROMPT_CALIBRATION.clear()
    engine._record_prompt_calibration(_messages(), "", SimpleNamespace(usage=None), "p", "m")
    assert not engine.PROMPT_CALIBRATION
