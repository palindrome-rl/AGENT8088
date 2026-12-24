"""Two ways a reply was cut off sooner than it had to be.

A configured provider.<name>.max_completion_tokens above the model profile's cap did nothing: a run set to 32,768
was asked for 20,000 on every call. And when an endpoint kept reasoning although a retry asked for thinking off,
the retry's smaller cap only cut it off sooner, until the run gave up.
"""


def _setup(engine, monkeypatch, provider=None, initial_cap=None):
    for flag in ("_INITIAL_CAP_SET", "_MIN_TOKENS_SET", "_THINKING_OFF_SET", "_ADAPTIVE_SET"):
        monkeypatch.setattr(engine, flag, False)
    if initial_cap is not None:
        monkeypatch.setattr(engine, "_INITIAL_CAP_SET", True)
        monkeypatch.setattr(engine, "INITIAL_COMPLETION_CAP", initial_cap)
    monkeypatch.setattr(engine, "OUTPUT_PROFILES", True)
    monkeypatch.setattr(engine, "MODEL_NAME", "qwen3.8-27b")
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "tb")
    monkeypatch.setitem(engine.PROVIDERS, "tb", dict(provider or {}))
    monkeypatch.setattr(engine, "_OUTPUT_PROFILE_SEEN", {})
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *a, **kw: (131072, 65000))


def _run(engine, monkeypatch, replies, **setup):
    from test_cutoff_recovery import Model
    model = Model(engine, monkeypatch, replies)
    _setup(engine, monkeypatch, **setup)  # after Model, which pins the old fixed caps
    trace = []
    engine.run_agent([{"role": "user", "content": "go"}], max_turns=10, tools_def=[],
                     allowed_tools={"read_text"}, trace=trace)
    return model, trace


def _done():
    from test_cutoff_recovery import _reply
    return _reply("done")


def _cutoff(reasoning):
    from test_cutoff_recovery import _reply
    return _reply("", "length", reasoning=reasoning)


def test_a_configured_reply_limit_raises_the_first_cap(engine, monkeypatch):
    model, trace = _run(engine, monkeypatch, [_done()], provider={"max_completion_tokens": "32768"})
    assert model.caps[0] == 32768
    named = next(s for s in trace if s.get("type") == "output_profile")
    assert named["cap_source"] == "the provider's max_completion_tokens"


def test_a_probed_limit_does_not_raise_it(engine, monkeypatch):
    monkeypatch.setitem(engine._PROBE_OWNER, "tb", {"model": "qwen3.8-27b", "max_completion_tokens": "32768"})
    model, _ = _run(engine, monkeypatch, [_done()], provider={"max_completion_tokens": "32768"})
    assert model.caps[0] == 20000


def test_initial_completion_cap_still_decides(engine, monkeypatch):
    model, _ = _run(engine, monkeypatch, [_done()], provider={"max_completion_tokens": "32768"}, initial_cap=16384)
    assert model.caps[0] == 16384


def test_ignored_thinking_off_keeps_the_full_cap(engine, monkeypatch):
    long = "Next I need to work this out. " * 100
    model, trace = _run(engine, monkeypatch, [_cutoff(long), _cutoff(long), _cutoff(long), _done()])
    assert model.thinking[2] == "length_retry" and model.caps[2] == 8192   # the first try is how it is found out
    assert model.caps[3] == model.caps[0] == 20000
    assert any(s.get("type") == "thinking_off_ignored" for s in trace)


def test_honoured_thinking_off_keeps_the_small_cap(engine, monkeypatch):
    model, trace = _run(engine, monkeypatch, [
        _cutoff("Next I need to work this out. " * 100), _cutoff("again " * 400), _cutoff(""), _done()])
    assert model.caps[3] <= 8192
    assert not any(s.get("type") == "thinking_off_ignored" for s in trace)
