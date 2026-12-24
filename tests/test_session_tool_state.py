"""Tool results stay with the chat that produced them.

The last tool's output, the stored outputs behind `last_output ref=...` and the
last write's diff used to be process-wide, so a new chat (another web chat, or
the CLI after /new or /resume) could read the previous chat's results.
"""

from types import SimpleNamespace

from agent8088 import web_server as web


def _run_in(engine, key, output, name="execute_shell"):
    """What a turn of chat `key` leaves behind: a last output and a stored one."""
    engine.activate_session_state(key)
    engine._last_tool_output, engine._last_tool_name = output, name
    engine._last_write_diff = ["--- a\n", "+++ b\n", f"+{output}\n"]
    return engine._OUTPUT_STORE.put(name, output)


def test_a_new_chat_does_not_see_the_last_output_of_another(engine):
    _run_in(engine, "web:a", "SECRET FROM A")
    engine.activate_session_state("web:b")
    got = engine.run_tool("last_output", {})
    assert "SECRET FROM A" not in got
    assert "No tool has been run yet" in got


def test_stored_outputs_of_another_chat_cannot_be_read_or_listed(engine):
    ref = _run_in(engine, "web:a", "SECRET FROM A")
    engine.activate_session_state("web:b")
    got = engine.run_tool("last_output", {"ref": ref})
    assert "SECRET FROM A" not in got
    assert "Still available: none" in got  # A's refs are not offered either


def test_the_last_diff_belongs_to_its_chat(engine):
    _run_in(engine, "web:a", "from a")
    engine.activate_session_state("web:b")
    assert not engine._last_write_diff


def test_switching_back_restores_the_chat_s_own_results(engine):
    ref = _run_in(engine, "web:a", "A OUTPUT")
    _run_in(engine, "web:b", "B OUTPUT")
    engine.activate_session_state("web:a")
    assert "A OUTPUT" in engine.run_tool("last_output", {})
    assert "A OUTPUT" in engine.run_tool("last_output", {"ref": ref})


def test_forgetting_a_chat_clears_it_whether_active_or_not(engine):
    _run_in(engine, "web:a", "A OUTPUT")
    _run_in(engine, "web:b", "B OUTPUT")
    engine.forget_session_state("web:a")       # waiting
    engine.forget_session_state("web:b")       # active
    assert "No tool has been run yet" in engine.run_tool("last_output", {})
    engine.activate_session_state("web:a")
    assert "No tool has been run yet" in engine.run_tool("last_output", {})


def test_the_number_of_kept_chats_is_bounded(engine):
    for n in range(engine._SESSION_STATE_LIMIT + 10):
        _run_in(engine, f"web:{n}", f"out {n}")
    assert len(engine._session_states) <= engine._SESSION_STATE_LIMIT


def test_run_agent_switches_state_only_for_the_outermost_turn(engine, monkeypatch):
    seen = []
    monkeypatch.setattr(engine, "_run_agent_loop",
                        lambda messages, **kw: seen.append(engine._session_state_key) or "ok")
    monkeypatch.setattr(engine, "ensure_mcp_ready", lambda: None)
    monkeypatch.setattr(engine, "refresh_shell_grounding", lambda: None)
    _run_in(engine, "web:a", "A OUTPUT")
    engine.run_agent([{"role": "user", "content": "hi"}], session_key="web:b", memory_capture=False)
    assert seen == ["web:b"]
    # No key (an inner or older caller): the state is left as it is.
    engine.run_agent([{"role": "user", "content": "hi"}], memory_capture=False)
    assert seen[-1] == "web:b"


# --- uploads -----------------------------------------------------------------

def _web_setup(monkeypatch, tmp_path, session):
    a = SimpleNamespace(ARTIFACTS_ROOT=tmp_path)
    c = SimpleNamespace(S=session)
    monkeypatch.setattr(web, "_eng", lambda: a)
    monkeypatch.setattr(web, "_cl", lambda: c)
    return a, c


def test_two_unnamed_chats_do_not_share_an_upload_folder(monkeypatch, tmp_path):
    first, second = SimpleNamespace(name=""), SimpleNamespace(name="")
    a, c = _web_setup(monkeypatch, tmp_path, first)
    assert web._attachment_index(a, c, first).parent != web._attachment_index(a, c, second).parent


def test_a_named_chat_keeps_the_folder_its_earlier_uploads_are_in(monkeypatch, tmp_path):
    session = SimpleNamespace(name="trip-plan")
    a, c = _web_setup(monkeypatch, tmp_path, session)
    (tmp_path / ".web-attachments" / "trip-plan").mkdir(parents=True)
    assert web._attachment_index(a, c, session).parent.name == "trip-plan"


def test_the_old_shared_draft_folder_is_never_reused(monkeypatch, tmp_path):
    session = SimpleNamespace(name="web-session")
    a, c = _web_setup(monkeypatch, tmp_path, session)
    (tmp_path / ".web-attachments" / "web-session").mkdir(parents=True)
    assert web._attachment_index(a, c, session).parent.name.startswith("chat-")
