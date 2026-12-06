"""A low per-reply output limit is shown to the user once and stated to the model every round.

Seen in use: a provider's replies were capped at 4,096 tokens. A thinking model writing a whole source file was cut
off again and again ("Model output reached its 4096-token limit"), and the only warning about the limit went to the
log file. Now the user sees one line saying where the limit comes from and how to raise it, and the model's system
prompt says how long a reply can be, so it keeps its reasoning short and writes large files in parts.
"""

import pytest

from agent8088 import capabilities


def test_no_budget_line_when_the_limit_is_ordinary(engine):
    assert engine._output_budget_prompt(20000) == ""
    assert engine._output_budget_prompt(8192) == ""
    assert engine._output_budget_prompt(0) == ""


def test_a_low_limit_gets_a_budget_line_with_a_part_size(engine):
    line = engine._output_budget_prompt(4096)
    assert "4,096 tokens" in line
    assert 'mode="append"' in line
    assert "6 KB" in line  # 4096 tokens * 3 chars / 2, in KB


def test_the_setting_turns_it_off(engine, monkeypatch):
    monkeypatch.setattr(engine, "LOW_OUTPUT_TOKENS", 0)
    assert engine._output_budget_prompt(1024) == ""
    engine._report_output_limit(1024, "the model's completion limit", "p", "m")
    entry = capabilities.get(capabilities.OUTPUT)
    assert entry is None or entry.state == capabilities.OK


@pytest.mark.parametrize("source, fix_part", [
    ("the model's completion limit", "provider.lan.max_completion_tokens"),
    ("initial_completion_cap in config", "initial_completion_cap"),
])
def test_a_low_limit_is_reported_once_with_its_source_and_fix(engine, source, fix_part):
    seen = []
    unsubscribe = capabilities.subscribe(seen.append)
    try:
        engine._report_output_limit(4096, source, "lan", "some-model")
        engine._report_output_limit(4096, source, "lan", "some-model")
    finally:
        unsubscribe()
    entry = capabilities.get(capabilities.OUTPUT)
    assert entry.state == capabilities.DEGRADED
    assert "4,096" in entry.active and source in entry.active
    assert fix_part in entry.fix
    assert len(seen) == 1  # the second report is not news


def test_an_ordinary_limit_is_not_news(engine):
    seen = []
    unsubscribe = capabilities.subscribe(seen.append)
    try:
        engine._report_output_limit(20000, "model profile", "lan", "m")
    finally:
        unsubscribe()
    assert seen == []


def _fake_model(engine, monkeypatch):
    prompts = []

    def fake(messages, tools, **kwargs):
        prompts.append(kwargs.get("system_prompt") or "")
        message = type("M", (), {"content": "Done.", "tool_calls": None})()
        return type("R", (), {"choices": [type("C", (), {"message": message, "finish_reason": "stop"})()]})()

    monkeypatch.setattr(engine, "_create_completion_with_fallback", fake)
    return prompts


def test_a_run_with_a_4096_completion_limit_states_the_budget(engine, monkeypatch):
    prompts = _fake_model(engine, monkeypatch)
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *a, **k: (65536, 4096))
    engine.run_agent([{"role": "user", "content": "say done"}], max_turns=2, system_prompt="BASE")
    assert prompts and prompts[0].startswith("BASE")
    assert "Output budget" in prompts[0] and "4,096 tokens" in prompts[0]
    assert capabilities.get(capabilities.OUTPUT).state == capabilities.DEGRADED


def test_a_run_with_a_large_limit_adds_nothing(engine, monkeypatch):
    prompts = _fake_model(engine, monkeypatch)
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *a, **k: (131072, 65000))
    engine.run_agent([{"role": "user", "content": "say done"}], max_turns=2, system_prompt="BASE")
    assert prompts and "Output budget" not in prompts[0]
