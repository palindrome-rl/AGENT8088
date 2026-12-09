"""run_agent's retry after a MAX_COMPLETION_TOKENS cutoff must match the
failure mode: a reasoning-only overflow needs a 'stop thinking' nudge and a
bigger budget on retry — not the 'split large work across calls' advice and
the same unchanged budget, which just reproduces the same failure.
"""

import pytest


@pytest.fixture(autouse=True)
def _discard_ladder(engine, monkeypatch):
    """These tests cover the discard-and-retry ladder after a cut-off, which cutoff_keep_reasoning=0 keeps."""
    monkeypatch.setattr(engine, "CUTOFF_KEEP_REASONING", False)


@pytest.fixture(autouse=True)
def _fixed_output_caps(engine, monkeypatch):
    """These tests are about the retry ladder at the old fixed caps (8192 / 4096 / 4096); the context-scaled defaults have their own tests."""
    for flag in ("_INITIAL_CAP_SET", "_MIN_TOKENS_SET", "_THINKING_OFF_SET"):
        monkeypatch.setattr(engine, flag, True)


def _length_response(content):
    return type("R", (), {"choices": [type("C", (), {
        "message": type("M", (), {"content": content})(),
        "finish_reason": "length",
    })()]})()


_PARTIAL_CALL = "✿FUNCTION✿: write_file ✿ARGS✿: {\"path\": \"a\", \"content\": \"xxxx"


def _stop_response(content):
    return type("R", (), {"choices": [type("C", (), {
        "message": type("M", (), {"content": content})(),
        "finish_reason": "stop",
    })()]})()


def test_reasoning_only_overflow_gets_stop_thinking_nudge(monkeypatch, engine):
    """finish_reason=length with NO visible content (all budget spent on an
    unclosed <think> block) must retry with an instruction to stop reasoning
    and answer immediately — not the generic 'split work into calls' text."""
    calls = []

    def _fake(messages, tools, max_tokens=None, **kw):
        calls.append({"messages": list(messages), "max_tokens": max_tokens})
        if len(calls) == 1:
            # Runaway, never-closed <think> block: _strip_reasoning drops it
            # entirely, so `content` at the cutoff is empty.
            return _length_response("<think>reasoning forever with no end")
        return _stop_response("the actual answer")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    result = engine.run_agent([{"role": "user", "content": "its still off"}],
                              max_turns=5)

    assert len(calls) == 2, "expected exactly one automatic retry"
    retry_nudge = calls[1]["messages"][-1]["content"]
    assert "stop reasoning" in retry_nudge.lower() or "do not think" in retry_nudge.lower()
    assert "split large work" not in retry_nudge.lower()
    assert result == "the actual answer"


def test_large_answer_overflow_keeps_split_work_nudge(monkeypatch, engine):
    """finish_reason=length with SOME visible content (a real answer/tool call
    in progress) should keep today's 'split large work across calls' advice."""
    calls = []

    def _fake(messages, tools, max_tokens=None, **kw):
        calls.append({"messages": list(messages), "max_tokens": max_tokens})
        if len(calls) == 1:
            return _length_response("x" * 500)  # a real, oversized answer
        return _stop_response("the actual answer")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    engine.run_agent([{"role": "user", "content": "hi"}], max_turns=5)

    retry_nudge = calls[1]["messages"][-1]["content"]
    assert "split large work" in retry_nudge.lower()


def test_retry_after_length_cutoff_gets_a_small_adaptive_cap(monkeypatch, engine):
    """A3.1: the retry is capped small (floor main_llm_min_tokens), not doubled."""
    calls = []

    def _fake(messages, tools, max_tokens=None, **kw):
        calls.append(max_tokens)
        if len(calls) == 1:
            return _length_response("<think>reasoning forever with no end")
        return _stop_response("the actual answer")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    engine.run_agent([{"role": "user", "content": "its still off"}], max_turns=5)

    # run_agent budgets from the ACTIVE model's probed limits, not the
    # module-level MAX_COMPLETION_TOKENS/CONTEXT_WINDOW defaults - limits are
    # probed from the endpoint at runtime rather than read from a hardcoded
    # catalogue (see providers.model_token_limits). Assert against the same
    # source the engine uses, or this test only passes when the probe happens
    # to agree with the defaults.
    context_window, completion_limit = engine._active_model_token_limits()
    first_cap, floor, _ = engine._output_cap_defaults(context_window)   # unset caps follow the context window
    assert calls[0] == min(completion_limit, first_cap)
    assert calls[1] == min(completion_limit, floor)  # the floor


@pytest.mark.parametrize("ctx,comp", [("1048576", "131072"), ("262144", "32768")])
def test_provider_config_override_sets_token_limits(monkeypatch, engine, ctx, comp):
    """Per-provider config keys (provider.<name>.context_window / max_completion_tokens)
    are the supported way to set model-specific limits without a hardcoded catalog."""
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "MODEL_NAME", "glm-5.3-flash")
    engine.PROVIDERS["ollama-cloud"] = {
        "model": "glm-5.3-flash",
        "context_window": ctx,
        "max_completion_tokens": comp,
    }

    context, completion = engine._active_model_token_limits()

    assert context == int(ctx)
    assert completion == int(comp)


def test_agent_call_receives_the_active_models_completion_limit(monkeypatch, engine):
    seen = []
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "MODEL_NAME", "glm-5.2")
    engine.PROVIDERS["ollama-cloud"] = {
        "model": "glm-5.2",
        "context_window": "1048576",
        "max_completion_tokens": "131072",
    }

    def _fake(messages, tools, max_tokens=None, **kw):
        seen.append(max_tokens)
        return _stop_response("done")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    result = engine.run_agent(
        [{"role": "user", "content": "build it"}], max_turns=1
    )
    assert result.endswith("\n\ndone")   # after the "no tool was run" verdict
    assert seen == [min(131_072, engine.INITIAL_COMPLETION_CAP or 131_072)]


def test_provider_token_override_wins_over_global_config(monkeypatch, engine):
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "MODEL_NAME", "glm-5.3-flash")
    engine.PROVIDERS["ollama-cloud"] = {
        "model": "glm-5.3-flash",
        "context_window": "200000",
        "max_completion_tokens": "24000",
    }
    engine.APP_CONFIG["context_window"] = "32768"
    engine.APP_CONFIG["max_completion_tokens"] = "8192"

    assert engine._active_model_token_limits() == (200_000, 24_000)


def test_probe_result_is_used_when_no_config_override(monkeypatch, engine):
    """When no per-provider or global config is set, a probed value stored in
    PROVIDERS[name] is used — this is how the endpoint probe feeds limits."""
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "MODEL_NAME", "kimi-k2.6")
    engine.PROVIDERS["ollama-cloud"] = {
        "model": "kimi-k2.6",
        "context_window": "262144",  # probed via /api/show, session-only
        "max_completion_tokens": "32768",  # probed from top_provider or model_info
    }
    engine.APP_CONFIG.pop("context_window", None)
    engine.APP_CONFIG.pop("max_completion_tokens", None)

    context, completion = engine._active_model_token_limits()
    assert context == 262144
    assert completion == 32768


def test_two_cutoffs_get_a_concise_last_recovery_attempt(monkeypatch, engine):
    calls = []

    def _fake(messages, tools, max_tokens=None, **kw):
        calls.append({"messages": list(messages), "max_tokens": max_tokens})
        if len(calls) < 3:
            return _length_response("<think>too long</think>")
        return _stop_response("recovered")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    result = engine.run_agent([{"role": "user", "content": "use a tool"}], max_turns=5)

    assert result == "recovered"
    assert calls[2]["max_tokens"] == engine.MAIN_LLM_MIN_TOKENS
    assert "within 200 tokens" in calls[2]["messages"][-1]["content"]


def test_turn_limit_reports_error_and_latest_tool_result(monkeypatch, engine):
    responses = iter((
        '✿FUNCTION✿: read_text ✿ARGS✿: {"filename": "first"}',
        '✿FUNCTION✿: read_text ✿ARGS✿: {"filename": "second"}',
    ))
    results = iter(("old skill text", "latest failure"))

    def completion(*_args, **_kwargs):
        return _stop_response(next(responses))

    monkeypatch.setattr(engine, "_create_completion_with_fallback", completion)
    monkeypatch.setattr(engine, "exec_tool", lambda *_args, **_kwargs: next(results))

    # Growth off: this test is about what the exhaustion REPORT says, and a
    # run that keeps earning rounds never reaches it. The wrap-up round is the
    # third completion, which the two-item iterator refuses -- so the fallback
    # path below is what gets exercised, which is the point.
    answer = engine.run_agent(
        [{"role": "user", "content": "test"}], max_turns=2,
        system_prompt="", tools_def=[], allowed_tools={"read_text"},
        dynamic_turns=False,
    )

    assert answer.startswith("Error: Agent reached the 2-turn limit")
    assert "latest failure" in answer
    assert "old skill text" not in answer


# ---------------------------------------------------------------------------
# Gap 1: /limits provider live override (set_provider_limit)
# ---------------------------------------------------------------------------

def test_set_provider_limit_writes_to_providers_and_config(monkeypatch, tmp_path, engine):
    """set_provider_limit mutates PROVIDERS, APP_CONFIG, and config.txt."""
    monkeypatch.setattr(engine, "CONFIG_PATH", tmp_path / "config.txt")
    engine.PROVIDERS["testprov"] = {"model": "m1"}
    engine.APP_CONFIG.clear()

    result = engine.set_provider_limit("testprov", "max_completion_tokens", "50000")

    assert result["new"] == 50000
    assert engine.PROVIDERS["testprov"]["max_completion_tokens"] == "50000"
    assert engine.APP_CONFIG["provider.testprov.max_completion_tokens"] == "50000"
    assert "provider.testprov.max_completion_tokens=50000" in (tmp_path / "config.txt").read_text()


def test_set_provider_limit_rejects_unknown_provider(monkeypatch, engine):
    with pytest.raises(KeyError):
        engine.set_provider_limit("nonexistent", "context_window", "1000")


def test_set_provider_limit_rejects_unknown_key(monkeypatch, engine):
    engine.PROVIDERS["testprov2"] = {"model": "m"}
    with pytest.raises(ValueError, match="unknown provider limit"):
        engine.set_provider_limit("testprov2", "temperature", "0.5")


def test_set_provider_limit_rejects_non_positive(monkeypatch, engine):
    engine.PROVIDERS["testprov3"] = {"model": "m"}
    with pytest.raises(ValueError):
        engine.set_provider_limit("testprov3", "context_window", "0")


def test_set_provider_limit_takes_effect_next_turn(monkeypatch, tmp_path, engine):
    """After set_provider_limit, _active_model_token_limits picks up the new value."""
    monkeypatch.setattr(engine, "CONFIG_PATH", tmp_path / "config.txt")
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "provX")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "provX")
    monkeypatch.setattr(engine, "MODEL_NAME", "m")
    engine.PROVIDERS["provX"] = {"model": "m"}

    engine.set_provider_limit("provX", "context_window", "500000")
    engine.set_provider_limit("provX", "max_completion_tokens", "60000")

    _ctx_after, _out_after = engine._active_model_token_limits()
    assert _ctx_after == 500000
    assert _out_after == 60000


# ---------------------------------------------------------------------------
# Gap 2: best-effort endpoint probe (probe_model_context_window + _maybe_probe)
# ---------------------------------------------------------------------------

def test_probe_finds_context_window_on_model_object():
    """probe_model_context_window reads a non-standard context_window field
    from /v1/models (the OpenAI-compatible fallback path)."""
    from agent8088 import providers

    class _M:
        id = "test-model"
        context_window = 256000

    class _Resp:
        data = [_M()]

    class _Client:
        base_url = "http://non-ollama.example.com/v1"
        api_key = ""
        class models:
            @staticmethod
            def list():
                return _Resp()

    ctx, out = providers.probe_model_context_window(_Client(), "test-model", provider_name="custom")
    assert ctx == 256000
    assert out is None


def test_probe_finds_top_provider_max_completion_tokens():
    """OpenRouter exposes max_completion_tokens inside top_provider dict."""
    from agent8088 import providers

    class _M:
        id = "test-or-model"
        context_length = 200000
        top_provider = {"max_completion_tokens": 8192}

    class _Resp:
        data = [_M()]

    class _Client:
        base_url = "http://openrouter.example.com/v1"
        api_key = ""
        class models:
            @staticmethod
            def list():
                return _Resp()

    ctx, out = providers.probe_model_context_window(_Client(), "test-or-model", provider_name="openrouter")
    assert ctx == 200000
    assert out == 8192


def test_probe_finds_top_level_max_completion_tokens():
    """Groq (and others) publish max_completion_tokens directly on the model
    object, not nested under top_provider like OpenRouter -- a 512-token
    classifier model (e.g. Llama Prompt Guard 2) reported this way was being
    missed entirely, so a real turn kept its 65000-token default and 400'd."""
    from agent8088 import providers

    class _M:
        id = "meta-llama/llama-prompt-guard-2-86m"
        context_window = 512
        max_completion_tokens = 512

    class _Resp:
        data = [_M()]

    class _Client:
        base_url = "http://groq.example.com/v1"
        api_key = ""
        class models:
            @staticmethod
            def list():
                return _Resp()

    ctx, out = providers.probe_model_context_window(
        _Client(), "meta-llama/llama-prompt-guard-2-86m", provider_name="groq")
    assert ctx == 512
    assert out == 512


def test_probe_returns_none_when_no_field():
    from agent8088 import providers

    class _M:
        id = "no-ctx-model"

    class _Resp:
        data = [_M()]

    class _Client:
        base_url = "http://non-ollama.example.com/v1"
        api_key = ""
        class models:
            @staticmethod
            def list():
                return _Resp()

    ctx, out = providers.probe_model_context_window(_Client(), "no-ctx-model", provider_name="custom")
    assert ctx is None
    assert out is None


def test_probe_returns_none_on_endpoint_error():
    from agent8088 import providers

    class _Client:
        base_url = "http://non-ollama.example.com/v1"
        api_key = ""
        class models:
            @staticmethod
            def list():
                raise ConnectionError("endpoint down")

    ctx, out = providers.probe_model_context_window(_Client(), "any-model", provider_name="custom")
    assert ctx is None
    assert out is None


def test_probe_uses_ollama_api_show_for_llama_provider(monkeypatch):
    """For ollama/ollama-cloud providers, the probe queries /api/show and reads
    model_info['<arch>.context_length']."""
    import httpx as _real_httpx
    from agent8088 import providers

    class _FakeResponse:
        status_code = 200
        def json(self):
            return {"model_info": {"llama.context_length": 131072}}

    def _fake_post(url, **kwargs):
        assert "/api/show" in url
        return _FakeResponse()

    monkeypatch.setattr(_real_httpx, "post", _fake_post)

    class _Client:
        base_url = "http://localhost:11434/v1"
        api_key = "ollama"

    ctx, out = providers.probe_model_context_window(_Client(), "llama3.3", provider_name="ollama")
    assert ctx == 131072
    assert out is None


def test_probe_uses_google_native_api_for_gemini(monkeypatch):
    """For gemini, the probe queries Google's native /v1beta/models/{id}."""
    import httpx as _real_httpx
    from agent8088 import providers

    class _FakeResponse:
        status_code = 200
        def json(self):
            return {"inputTokenLimit": 1048576, "outputTokenLimit": 65536}

    def _fake_get(url, **kwargs):
        assert "generativelanguage.googleapis.com" in url
        return _FakeResponse()

    monkeypatch.setattr(_real_httpx, "get", _fake_get)

    class _Client:
        base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
        api_key = "test-key"

    ctx, out = providers.probe_model_context_window(_Client(), "gemini-2.5-flash", provider_name="gemini")
    assert ctx == 1048576
    assert out == 65536


def test_maybe_probe_stores_in_providers_session_only(monkeypatch, engine):
    """_maybe_probe_context_window stores a probed value in PROVIDERS but
    does NOT persist to config.txt."""
    engine._PROBED_LIMITS.clear()
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "probeprov")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "probeprov")
    monkeypatch.setattr(engine, "MODEL_NAME", "probed-model")
    engine.PROVIDERS["probeprov"] = {"model": "probed-model"}
    engine.APP_CONFIG.pop("context_window", None)

    class _FakeClient:
        pass

    def _fake_probe(client, model_id, provider_name="", timeout=5):
        return 786432, 16384

    monkeypatch.setattr(engine, "client", _FakeClient())
    import agent8088.providers as _prov
    monkeypatch.setattr(_prov, "probe_model_context_window", _fake_probe)

    engine._maybe_probe_context_window()

    assert engine.PROVIDERS["probeprov"]["context_window"] == "786432"
    assert engine.PROVIDERS["probeprov"]["max_completion_tokens"] == "16384"
    assert ("probeprov", "probed-model") in engine._PROBED_LIMITS


def test_probe_reprobes_when_switching_models_on_same_provider(monkeypatch, engine):
    """Switching models on the same provider must re-probe — context window
    is per-model, not per-provider."""
    engine._PROBED_LIMITS.clear()
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "ollama-cloud")
    engine.PROVIDERS["ollama-cloud"] = {"model": "kimi-k2.6"}
    engine.APP_CONFIG.pop("context_window", None)

    probe_calls = []

    def _fake_probe(client, model_id, provider_name="", timeout=5):
        if "kimi" in model_id:
            probe_calls.append(("kimi", 262144))
            return 262144, None
        else:
            probe_calls.append(("qwen", 131072))
            return 131072, None

    class _FakeClient:
        pass

    monkeypatch.setattr(engine, "client", _FakeClient())
    import agent8088.providers as _prov
    monkeypatch.setattr(_prov, "probe_model_context_window", _fake_probe)

    # Switch to kimi — should probe and get 262144
    monkeypatch.setattr(engine, "MODEL_NAME", "kimi-k2.6")
    engine.PROVIDERS["ollama-cloud"]["model"] = "kimi-k2.6"
    engine._maybe_probe_context_window()
    assert engine.PROVIDERS["ollama-cloud"]["context_window"] == "262144"

    # Clear the provider's context_window to simulate switching models
    # (activate_model doesn't clear it, but _PROBED_LIMITS cache prevents reuse)
    # Switch to qwen — should re-probe and get 131072
    monkeypatch.setattr(engine, "MODEL_NAME", "qwen3.5:397b")
    engine.PROVIDERS["ollama-cloud"]["model"] = "qwen3.5:397b"
    engine.PROVIDERS["ollama-cloud"]["context_window"] = None
    engine._maybe_probe_context_window()
    assert engine.PROVIDERS["ollama-cloud"]["context_window"] == "131072"
    assert len(probe_calls) == 2  # both models were probed


def test_maybe_probe_skips_when_context_already_set(monkeypatch, engine):
    """If the provider already has context_window, no probe runs."""
    engine._PROBED_LIMITS.clear()
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "hasctx")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "hasctx")
    monkeypatch.setattr(engine, "MODEL_NAME", "m")
    engine.PROVIDERS["hasctx"] = {"model": "m", "context_window": "999999"}

    probe_called = []
    import agent8088.providers as _prov
    monkeypatch.setattr(_prov, "probe_model_context_window",
                        lambda *a, **kw: probe_called.append(1) or 123)

    engine._maybe_probe_context_window()

    assert probe_called == []  # probe was not called
    assert engine.PROVIDERS["hasctx"]["context_window"] == "999999"


# ---------------------------------------------------------------------------
# Gap 3: CWD config.txt isolation
# ---------------------------------------------------------------------------

def test_cwd_config_is_selected_when_present(monkeypatch, tmp_path):
    """When ./config.txt exists in CWD, it is used exclusively (no global)."""
    import importlib
    import sys
    from pathlib import Path

    local_config = tmp_path / "config.txt"
    local_config.write_text("default_provider=localprov\nmodel_name=local-model\n")

    monkeypatch.delenv("AGENT8088_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from agent8088 import engine as mod
    reloaded = importlib.reload(mod)

    assert reloaded.CONFIG_PATH.resolve() == local_config.resolve()
    assert reloaded.APP_CONFIG.get("default_provider") == "localprov"
    assert reloaded.APP_CONFIG.get("model_name") == "local-model"


def test_cwd_config_isolated_from_global(monkeypatch, tmp_path):
    """/limits provider writes go to the CWD config, not the global."""
    import importlib
    import sys
    from pathlib import Path

    local_config = tmp_path / "config.txt"
    local_config.write_text("default_provider=localprov\n")

    monkeypatch.delenv("AGENT8088_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from agent8088 import engine as mod
    reloaded = importlib.reload(mod)

    reloaded.PROVIDERS["localprov"] = {"model": "local-model"}
    reloaded.set_provider_limit("localprov", "context_window", "200000")

    content = local_config.read_text()
    assert "provider.localprov.context_window=200000" in content


def _set_limits(monkeypatch, engine, ctx, comp):
    monkeypatch.setattr(engine, "ACTIVE_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "DEFAULT_PROVIDER", "ollama-cloud")
    monkeypatch.setattr(engine, "MODEL_NAME", "qwen-small-window")
    engine.PROVIDERS["ollama-cloud"] = {
        "model": "qwen-small-window", "context_window": str(ctx),
        "max_completion_tokens": str(comp),
        # Native tools, so the schemas are sent with the request and the
        # clamp below must make room for them too.
        "native_tools": True,
    }


def _request_tokens(engine, messages, tools, system_prompt, max_tokens):
    import json
    prompt = (engine._estimate_context_chars(messages, system_prompt or "")
              + len(json.dumps(tools or []))) // 4
    return prompt + max_tokens


def test_request_never_exceeds_the_context_window(monkeypatch, engine):
    """A strict server (vLLM) rejects prompt + max_tokens > max_model_len with a
    400, which ends the turn. The request must shrink max_tokens to fit."""
    _set_limits(monkeypatch, engine, 32768, 8192)
    monkeypatch.setattr(engine, "COMPACTION_THRESHOLD_PCT", 0)  # isolate the clamp
    seen = []

    def _fake(messages, tools, max_tokens=None, system_prompt=None, **kw):
        seen.append(_request_tokens(engine, messages, tools, system_prompt, max_tokens))
        if len(seen) == 1:
            return _length_response("<think>reasoning forever with no end")
        return _stop_response("done")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    big = "word " * 8000  # ~10k tokens of history; prompt still fits the window
    engine.run_agent([{"role": "user", "content": big}], max_turns=5)

    assert len(seen) == 2
    assert all(total <= 32768 for total in seen), seen


def test_cutoff_ladder_discards_replies_and_ends_with_no_tools_round(monkeypatch, engine):
    """A3.2-A3.5: truncated replies are not stored, thinking goes off from the
    2nd cut-off, and the Nth cut-off ends in one tool-less round + config note."""
    monkeypatch.setattr(engine, "LENGTH_CUTOFF_MAX_RETRIES", 4)
    monkeypatch.setattr(engine, "compact_messages", lambda *a, **k: False)
    calls = []

    def _fake(messages, tools, max_tokens=None, **kw):
        calls.append({"messages": list(messages), "tools": tools, "kw": kw})
        if tools == []:
            return _stop_response("partial work")
        return _length_response(_PARTIAL_CALL)

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    trace = []
    result = engine.run_agent([{"role": "user", "content": "go"}], max_turns=10, trace=trace)

    assert len(calls) == 5 and calls[-1]["tools"] == []
    assert [c["kw"].get("thinking") for c in calls[:4]] == [None, None, "length_retry", "length_retry"]
    assert not any(m["content"] == _PARTIAL_CALL for m in calls[-1]["messages"])
    assert "partial work" in result and "main_llm_min_tokens" in result
    kinds = {t["type"] for t in trace}
    assert {"length_cutoff", "retry_mode", "final_round_no_tools"} <= kinds


def test_extract_reasoning_keeps_whitespace_chunks(engine):
    d = type("D", (), {"reasoning_content": " "})()
    assert engine._extract_reasoning(d) == " "
    assert engine._extract_reasoning(type("D", (), {"reasoning": chr(10)})()) == chr(10)


def test_cutoff_then_recovery_resets_cap_and_keeps_roles_alternating(monkeypatch, engine):
    """End to end: two cut-offs, a normal reply, then a fresh turn -- full cap,
    normal thinking, cap_reset traced, and no two same-role messages in a row."""
    seen = []

    def _fake(messages, tools, max_tokens=None, **kw):
        seen.append({"roles": [m["role"] for m in messages], "max": max_tokens,
                     "thinking": kw.get("thinking")})
        return _length_response(_PARTIAL_CALL) if len(seen) <= 2 else _stop_response("done")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    trace = []
    assert engine.run_agent([{"role": "user", "content": "go"}], max_turns=6, trace=trace) == "done"
    assert seen[2]["thinking"] == "length_retry" and seen[1]["max"] > seen[0]["max"]  # a cut-off tool call earns room
    assert not any(a == b for r in (s["roles"] for s in seen) for a, b in zip(r, r[1:]) if a == "assistant")
    assert any(t["type"] == "cap_reset" and t["after_cutoffs"] == 2 for t in trace)


def test_zero_max_retries_never_ends_the_run_on_cutoffs(monkeypatch, engine):
    """length_cutoff_max_retries=0 disables the final no-tools round."""
    monkeypatch.setattr(engine, "LENGTH_CUTOFF_MAX_RETRIES", 0)
    monkeypatch.setattr(engine, "compact_messages", lambda *a, **k: False)
    calls = []

    def _fake(messages, tools, max_tokens=None, **kw):
        calls.append(tools)
        return _length_response("x" * 30) if len(calls) <= 5 else _stop_response("done")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    assert engine.run_agent([{"role": "user", "content": "go"}], max_turns=10) == "done"
    assert [] not in calls  # no tool-less final round


def test_adaptive_cap_never_exceeds_the_completion_limit(monkeypatch, engine):
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *a: (131072, 1000))
    sizes = []

    def _fake(messages, tools, max_tokens=None, **kw):
        sizes.append(max_tokens)
        return _length_response("x") if len(sizes) == 1 else _stop_response("ok")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    engine.run_agent([{"role": "user", "content": "go"}], max_turns=5)
    assert sizes[1] <= 1000


def test_adjacent_user_turns_are_folded_before_sending(engine):
    sent = engine._normalised_messages("sys", [
        {"role": "user", "content": "prompt"},
        {"role": "user", "content": "harness note"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": [{"type": "text", "text": "image turn"}]},
        {"role": "user", "content": "after image"},
    ])
    roles = [m["role"] for m in sent]
    assert roles == ["system", "user", "assistant", "user", "user"]
    assert sent[1]["content"] == "prompt" + chr(10) * 2 + "harness note"


def test_length_retry_merges_template_kwargs(monkeypatch, engine):
    monkeypatch.setattr(engine, "_provider_extra_body",
                        lambda name: {"chat_template_kwargs": {"keep": 1}})
    monkeypatch.setattr(engine, "_length_retry_extra_body",
                        lambda name: {"chat_template_kwargs": {"enable_thinking": False}})
    seen = {}

    class _Completions:
        def create(self, **kw):
            seen.update(kw)
            return _stop_response("ok")

    client = type("C", (), {"chat": type("Ch", (), {"completions": _Completions()})()})()
    engine._create_completion(client, [{"role": "user", "content": "hi"}], [],
                              model_name="m", provider_name="vllm", thinking="length_retry")
    assert seen["extra_body"]["chat_template_kwargs"] == {"keep": 1, "enable_thinking": False}


def test_any_400_on_the_length_retry_call_retries_without_extras(engine):
    exc = type("E", (Exception,), {"status_code": 400})(
        "Invalid value: 'none'. Supported values are: 'low', 'medium', 'high'.")
    assert engine._extras_rejected(exc, "length_retry")
    assert not engine._extras_rejected(exc, None)


def test_extract_reasoning_reads_the_gemini_nested_shape(engine):
    d = type("D", (), {"reasoning_content": {"reasoningContent": {"reasoningText": {"text": "plan"}}}})()
    assert engine._extract_reasoning(d) == "plan"


def test_first_call_cap_is_bounded_and_can_be_disabled(monkeypatch, engine):
    """A runaway first call must not be allowed the provider's whole limit."""
    seen = []

    def _fake(messages, tools, max_tokens=None, **kw):
        seen.append(max_tokens)
        return _stop_response("done")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *a, **k: (1000000, 16384))
    monkeypatch.setattr(engine, "INITIAL_COMPLETION_CAP", 8192)
    engine.run_agent([{"role": "user", "content": "hi"}], max_turns=2)
    monkeypatch.setattr(engine, "INITIAL_COMPLETION_CAP", 0)
    engine.run_agent([{"role": "user", "content": "hi"}], max_turns=2)
    assert seen == [8192, 16384]


def test_cut_off_tool_call_retry_gets_a_larger_cap(monkeypatch, engine):
    """A tool call that was being written needs room: the retry doubles the cap."""
    seen = []

    def _fake(messages, tools, max_tokens=None, **kw):
        seen.append(max_tokens)
        if len(seen) == 1:
            return _length_response('✿FUNCTION✿: write_file ✿ARGS✿: {"path": "a", "content": "xx')
        return _stop_response("done")

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    monkeypatch.setattr(engine, "_active_model_token_limits", lambda *a, **k: (1000000, 16384))
    monkeypatch.setattr(engine, "INITIAL_COMPLETION_CAP", 4096)
    engine.run_agent([{"role": "user", "content": "go"}], max_turns=4)
    assert seen[:2] == [4096, 8192]


def test_two_prose_loops_end_in_the_final_no_tools_round(monkeypatch, engine):
    """Plain text with no call in progress is a loop: stop after two, not four."""
    monkeypatch.setattr(engine, "LENGTH_CUTOFF_MAX_RETRIES", 4)
    monkeypatch.setattr(engine, "compact_messages", lambda *a, **k: False)
    calls = []

    def _fake(messages, tools, max_tokens=None, **kw):
        calls.append(tools)
        if tools == []:
            return _stop_response("partial work")
        return _length_response("Wait, let me re-check the board. " * 5)

    monkeypatch.setattr(engine, "_create_completion_with_fallback", _fake)
    trace = []
    result = engine.run_agent([{"role": "user", "content": "go"}], max_turns=10, trace=trace)
    assert len(calls) == 3 and calls[-1] == []
    assert "partial work" in result
    assert [t["kind"] for t in trace if t["type"] == "length_cutoff"] == ["prose", "prose"]


def test_clean_tool_name_salvages_only_registered_tools(engine):
    assert engine._clean_tool_name("execute_shell") == "execute_shell"
    assert engine._clean_tool_name("execute_shell ✿ARGS✿:") == "execute_shell"
    assert engine._clean_tool_name("not_a_tool ✿ARGS✿:") == "not_a_tool ✿ARGS✿:"
    assert engine._clean_tool_name("") == ""


def test_native_tool_text_uses_the_salvaged_name(engine):
    fn = type("F", (), {"name": "execute_shell ✿ARGS✿:", "arguments": '{"command": "ls"}'})()
    msg = type("M", (), {"tool_calls": [type("T", (), {"function": fn})()]})()
    text = engine._native_tool_text(msg)
    assert text.startswith("✿FUNCTION✿: execute_shell ✿ARGS✿: {")
    assert engine.find_tool_calls(text, {"execute_shell"})[0]["name"] == "execute_shell"
