"""Auto-compaction says what it did, and a failed summary still shrinks the context.

Seen in use: on a slow server the context "wasn't really being compressed". Auto-compaction ran, or failed, with
only a log line, and a failed summary was simply retried three turns later while the history kept growing. Now every
auto-compaction prints one line with the sizes, and a failed one trims old tool output (no model call) right away.
"""


def _response(content="done"):
    message = type("M", (), {"content": content, "tool_calls": None})()
    return type("R", (), {"choices": [type("C", (), {"message": message, "finish_reason": "stop"})()]})()


def _tool_result(text):
    return {"role": "user", "content": f"Tool result (execute_shell):\n{text}"}


def _setup(monkeypatch, engine, compact):
    monkeypatch.setattr(engine, "COMPACTION_THRESHOLD_PCT", 75)
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *args: (100, 20))
    monkeypatch.setattr(engine, "_estimate_context_chars", lambda *args: 400)
    monkeypatch.setattr(engine, "compact_messages", compact)
    monkeypatch.setattr(engine, "_create_completion_with_fallback", lambda *args, **kwargs: _response())


def _run(engine, messages):
    notices, trace = [], []
    answer = engine.run_agent(messages, max_turns=1, trace=trace,
                              on_result=lambda name, text: notices.append((name, text)))
    return answer, notices, [step for step in trace if step.get("type") == "compaction"]


def test_a_successful_compaction_is_shown(monkeypatch, engine):
    def compact(active, **kwargs):
        active[:] = [{"role": "system", "content": "summary"}, *active[-6:]]
        return True

    _setup(monkeypatch, engine, compact)
    answer, notices, steps = _run(engine, [{"role": "user", "content": "x"} for _ in range(8)])
    assert answer == "done"
    assert any(text.startswith("Context compacted: older messages summarized") for _, text in notices)
    assert steps and steps[0]["ok"] is True


def test_a_failed_compaction_trims_old_tool_output_and_says_so(monkeypatch, engine):
    def compact(active, **kwargs):
        raise RuntimeError("504 stream idle timeout")

    _setup(monkeypatch, engine, compact)
    big = "line of build output\n" * 200
    messages = [{"role": "user", "content": "build it"}, *[_tool_result(big) for _ in range(8)],
                {"role": "user", "content": "go on"}]
    answer, notices, steps = _run(engine, messages)
    assert answer == "done"
    text = next(text for _, text in notices if text.startswith("Context compaction failed"))
    assert "504 stream idle timeout" in text and "trimmed" in text and "tried again in 3 turns" in text
    assert steps[0]["ok"] is False and steps[0]["trimmed_tool_outputs"] >= 1
    assert steps[0]["failure"]
    # The newest messages are untouched; older tool output is cut to its head.
    assert any(m.get("content") == "go on" for m in messages[-3:])
    assert len(messages[1]["content"]) < len(big)


def test_an_empty_summary_with_nothing_to_trim_is_still_shown(monkeypatch, engine):
    _setup(monkeypatch, engine, lambda *args, **kwargs: False)
    answer, notices, steps = _run(engine, [{"role": "user", "content": "x"} for _ in range(8)])
    assert answer == "done"
    assert any("Context compaction failed (the summary came back empty); it is tried again" in text
               for _, text in notices)
    assert "trimmed_tool_outputs" not in steps[0]


def test_no_notice_when_no_compaction_was_needed(monkeypatch, engine):
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *args: (100000, 20))
    monkeypatch.setattr(engine, "_create_completion_with_fallback", lambda *args, **kwargs: _response())
    notices = []
    engine.run_agent([{"role": "user", "content": "hi"}], max_turns=1,
                     on_result=lambda name, text: notices.append(text))
    assert not any("Context compact" in text for text in notices)


def test_notice_wording(engine):
    assert engine._compaction_notice(True, "", 0, 90000, 30000, 131072, 3) == (
        "Context compacted: older messages summarized (90,000 → 30,000 tokens of 131,072).")
    assert "trimmed 1 old tool output instead" in engine._compaction_notice(False, "x", 1, 9, 5, 0, 3)
