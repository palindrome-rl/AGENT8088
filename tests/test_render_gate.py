"""Before a final reply is accepted for a page this run wrote, the harness renders the page and sends findings back, within bounds."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import ui_fixtures as F  # noqa: E402

from agent8088 import render_check as R  # noqa: E402
from agent8088.trajectory import TrajectoryState  # noqa: E402


def _render(**kw):
    base = dict(status="ok", page_errors=[], console_errors=[], blocked=[], animating=False, layout={}, note="", png=None,
                input_change=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_an_input_that_changed_nothing_is_said_once_and_softly():
    quiet = _render(input_change=0.0, layout={"issues": {"textItems": 1}})
    assert "changed nothing on the page" in R.auto_findings(quiet, 0.3)
    assert R.auto_findings(_render(input_change=0.2, layout={"issues": {"textItems": 1}}), 0.3) == ""
    assert R.auto_findings(_render(input_change=0.0, animating=True, layout={"issues": {"textItems": 1}}), 0.3) == ""
    assert R.auto_findings(_render(input_change=None, layout={"issues": {"textItems": 1}}), 0.3) == ""


@pytest.fixture
def project(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(engine, "ALLOWED_PATHS", [tmp_path])
    monkeypatch.setattr(engine, "ARTIFACTS_ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(engine, "COMPLETION_RENDER_GATE", True)
    return tmp_path


@pytest.fixture
def fake(engine, monkeypatch):
    calls = []
    box = {"layout": {"vw": 1280, "vh": 720, "scrollW": 1280, "scrollH": 2400, "issues": {"textItems": 2}}}

    def render_file(path, out_png, **kwargs):
        calls.append(kwargs)
        Path(out_png).write_bytes(b"x")
        return _render(png=out_png, **box)

    monkeypatch.setattr(engine.render_check, "render_file", render_file)
    monkeypatch.setattr(engine.render_check, "ink_share", lambda png: 0.5)
    return calls, box


def _state(project, page):
    state = TrajectoryState({}, goal="build it", message_count=1, workspace=str(project))
    state.data["written_paths"] = [str(page), str(project / "game.js")]
    return state


def test_findings_send_the_reply_back_once_per_change_of_the_page(engine, project, fake):
    calls, box = fake
    page = F.clean_page(project)
    state = _state(project, page)
    nudge = engine._render_gate_step(state, state.written_paths())
    assert nudge.kind == "render" and "so it scrolls" in nudge.text and "index.html" in nudge.text
    assert calls[0]["input_probe"] is True and calls[0]["extra_probe"] is True
    assert engine._render_gate_step(state, state.written_paths()) is None       # same page content: not asked again
    (project / "game.js").write_text(F.CLEAN_SCRIPT + "// changed\n")
    assert engine._render_gate_step(state, state.written_paths()).kind == "render"
    (project / "game.js").write_text(F.CLEAN_SCRIPT + "// changed again\n")
    assert engine._render_gate_step(state, state.written_paths()) is None       # rounds are spent (2)
    assert len(calls) == 2


def test_a_clean_render_asks_nothing(engine, project, fake):
    _, box = fake
    box["layout"] = {"issues": {"textItems": 2}}
    page = F.clean_page(project)
    state = _state(project, page)
    assert engine._render_gate_step(state, state.written_paths()) is None
    assert engine._render_gate_note(state) == ""


def test_off_by_default_and_skipped_for_a_page_the_write_check_reports(engine, project, fake, monkeypatch):
    calls, _ = fake
    page = F.missing_script_page(project)
    state = _state(project, page)
    state.note_write_problem(str(page), "points at local files that are not there: game.js")
    assert engine._render_gate_step(state, state.written_paths()) is None
    monkeypatch.setattr(engine, "COMPLETION_RENDER_GATE", False)
    page2 = F.clean_page(project / "b")
    assert engine._render_gate_step(_state(project, page2), [str(page2)]) is None
    assert not calls


def test_a_render_that_does_not_work_ends_the_gate_for_the_run(engine, project, fake, monkeypatch):
    calls, _ = fake
    monkeypatch.setattr(engine.render_check, "render_file", lambda *a, **k: _render(status="unavailable", note="no chromium"))
    page = F.clean_page(project)
    state = _state(project, page)
    assert engine._render_gate_step(state, state.written_paths()) is None
    assert state.data["render_gate"]["off"] is True


def test_the_last_stretch_of_the_clock_skips_it(engine, project, fake, monkeypatch):
    calls, _ = fake
    monkeypatch.setattr(engine, "_answer_time", lambda budget, turn_seconds=0.0: True)
    page = F.clean_page(project)
    state = _state(project, page)
    assert engine._render_gate_step(state, state.written_paths()) is None
    assert not calls


def test_what_is_still_wrong_at_the_end_is_named_while_the_page_is_unchanged(engine, project, fake):
    page = F.clean_page(project)
    state = _state(project, page)
    engine._render_gate_step(state, state.written_paths())
    assert engine._render_gate_note(state).startswith("Render check (index.html): the page is larger than the window")
    (project / "game.js").write_text("// rewritten after the check\n")
    assert engine._render_gate_note(state) == ""


needs_chromium = pytest.mark.skipif(R.chromium_executable() is None, reason="Chromium is not installed here")


@needs_chromium
def test_real_input_probe_tells_a_reacting_page_from_a_dead_one(tmp_path):
    def probe(page):
        render = R.render_file(page, tmp_path / "s.png", width=640, height=400, wait_ms=200, full_page=False, timeout=20,
                               extra_probe=True, input_probe=True)
        assert render.status == "ok", render.note
        return render.input_change

    dead = F.clean_page(tmp_path / "dead")
    # the clean fixture redraws the same picture every frame (it is "animating" only if the picture changes), so it never reacts
    assert probe(dead) is not None and probe(dead) < R.INPUT_CHANGE_SHARE
    alive = tmp_path / "alive"
    alive.mkdir()
    (alive / "index.html").write_text(
        "<!doctype html><body style='margin:0'><div id=d style='width:100%;height:100vh;background:#fff'></div>"
        "<script>document.addEventListener('click',()=>{d.style.background='#c00'})</script></body>")
    assert probe(alive / "index.html") > 0.5
