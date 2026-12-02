"""Looking up the tools again and again is answered with a pointer to do the work, not with the catalogue again.

In small-model tests a run spent its early requests on describe_capabilities and describe_tool with different
arguments, so the repeat cache never caught it, and then answered in prose. After DISCOVERY_CALL_LIMIT such calls in a
row with no working tool between them, the next one is not run.
"""
from tests.test_completion_pipeline import Script, _call, eng, failing_then_ok  # noqa: F401


def _lookup(n: int) -> str:
    return _call("describe_tool", tool_name=f"tool_{n}")


def _run(eng, monkeypatch, replies):
    ran = []
    base = failing_then_ok(["ok"])

    def tool(name, arguments, depth=0):
        ran.append(name)
        return base(name, arguments, depth)

    Script(eng, monkeypatch, replies, tool=tool)
    trace = []
    eng.run_agent([{"role": "user", "content": "say hi"}], max_turns=12, tools_def=[],
                  allowed_tools={"describe_tool", "describe_capabilities", "execute_shell"}, trace=trace)
    return ran, trace


def test_lookups_past_the_limit_are_not_run(eng, monkeypatch):
    replies = [_lookup(n) for n in range(eng.DISCOVERY_CALL_LIMIT + 2)] + ["Done."]
    ran, trace = _run(eng, monkeypatch, replies)
    assert ran.count("describe_tool") == eng.DISCOVERY_CALL_LIMIT
    assert [s for s in trace if s.get("type") == "discovery_limit"]


def test_a_working_call_in_between_resets_the_count(eng, monkeypatch):
    limit = eng.DISCOVERY_CALL_LIMIT
    replies = ([_lookup(n) for n in range(limit)] + [_call("execute_shell", command="echo hi")]
               + [_lookup(10 + n) for n in range(limit)] + ["Done."])
    ran, trace = _run(eng, monkeypatch, replies)
    assert ran.count("describe_tool") == 2 * limit
    assert not [s for s in trace if s.get("type") == "discovery_limit"]


def test_zero_turns_the_limit_off(eng, monkeypatch):
    monkeypatch.setattr(eng, "DISCOVERY_CALL_LIMIT", 0)
    ran, _ = _run(eng, monkeypatch, [_lookup(n) for n in range(5)] + ["Done."])
    assert ran.count("describe_tool") == 5
