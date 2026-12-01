"""After a page is written the harness renders it and reports what is measurably wrong, in one quiet line."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
import ui_fixtures as F  # noqa: E402

from agent8088 import render_check as R  # noqa: E402
from agent8088.trajectory import TrajectoryState  # noqa: E402


def _render(**kw):
    base = dict(status="ok", page_errors=[], console_errors=[], blocked=[], animating=False, layout={}, note="", png=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_nothing_to_say_is_an_empty_line():
    assert R.auto_findings(_render(layout={"issues": {"textItems": 3}}), 0.2) == ""


def test_blank_is_only_said_for_a_still_page_with_no_text():
    assert "blank" in R.auto_findings(_render(), 0.0)
    assert "blank" not in R.auto_findings(_render(animating=True), 0.0)
    assert "blank" not in R.auto_findings(_render(layout={"issues": {"textItems": 2}}), 0.0)


def test_findings_are_joined_and_the_first_page_error_leads():
    layout = {"vw": 1280, "vh": 720, "scrollW": 1280, "scrollH": 2400,
              "issues": {"clippedCount": 1, "clipped": ["Press space"], "outsideCount": 0, "empty": 2, "textItems": 4}}
    line = R.auto_findings(_render(page_errors=["ReferenceError: x is not defined", "other"], layout=layout), 0.2)
    assert line.startswith("page error: ReferenceError: x is not defined (+1 more)")
    assert "scrolls" in line and 'cut off by its own box ("Press space")' in line and "2 bordered boxes with nothing in them" in line


# ---- the engine side, with the render faked ----------------------------------------------------------------

@pytest.fixture
def project(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(engine, "ALLOWED_PATHS", [tmp_path])
    monkeypatch.setattr(engine, "ARTIFACTS_ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(engine, "AUTO_RENDER_CHECKS", True)
    return tmp_path


@pytest.fixture
def fake_render(engine, monkeypatch):
    calls = []
    findings = {"layout": {"issues": {"clippedCount": 1, "clipped": ["Hi"], "textItems": 1}}}

    def render_file(path, out_png, **kwargs):
        calls.append(kwargs)
        Path(out_png).write_bytes(b"x")
        return _render(png=out_png, **findings)

    monkeypatch.setattr(engine.render_check, "render_file", render_file)
    monkeypatch.setattr(engine.render_check, "ink_share", lambda png: 0.5)
    return calls, findings


def _state(tmp_path):
    return TrajectoryState({}, goal="build it", message_count=1, workspace=str(tmp_path))


def _wrote(engine, state, path, bump=1):
    state.data.setdefault("written_paths", []).append(str(path))
    state.data["mutation_count"] = state.mutation_count() + bump
    return engine._auto_render_note("write_file", {"filename": str(path)}, True, state)


def test_a_finished_page_gets_one_line_with_the_finding(engine, project, fake_render):
    calls, _ = fake_render
    page = F.clean_page(project)
    note = _wrote(engine, _state(project), page)
    assert note.startswith("\n[render: index.html: 1 text item cut off by its own box")
    assert calls and calls[0]["extra_probe"] is True


def test_off_by_default_and_not_for_other_files(engine, project, fake_render, monkeypatch):
    calls, _ = fake_render
    page = F.clean_page(project)
    (project / "notes.md").write_text("x")
    state = _state(project)
    assert _wrote(engine, state, project / "notes.md") == ""
    monkeypatch.setattr(engine, "AUTO_RENDER_CHECKS", False)
    assert _wrote(engine, state, page) == ""
    assert not calls


def test_a_page_the_write_check_still_reports_is_not_rendered(engine, project, fake_render):
    calls, _ = fake_render
    page = F.missing_script_page(project)
    state = _state(project)
    state.note_write_problem(str(page), "points at local files that are not there: game.js")
    assert _wrote(engine, state, page) == ""
    assert not calls


def test_one_render_per_few_edits_and_never_twice_for_the_same_content(engine, project, fake_render):
    calls, _ = fake_render
    page = F.clean_page(project)
    state = _state(project)
    assert _wrote(engine, state, page)
    assert _wrote(engine, state, project / "game.js") == ""          # one change since: too soon
    (project / "game.js").write_text(F.CLEAN_SCRIPT + "// edit\n")
    assert _wrote(engine, state, project / "game.js")                 # two changes and new content
    assert len(calls) == 2
    assert _wrote(engine, state, project / "game.js", bump=2) == ""   # same content as the last render
    assert len(calls) == 2


def test_the_budget_caps_renders_and_a_missing_browser_stops_them(engine, project, fake_render, monkeypatch):
    calls, _ = fake_render
    monkeypatch.setattr(engine, "AUTO_RENDER_MAX", 1)
    page = F.clean_page(project)
    state = _state(project)
    assert _wrote(engine, state, page)
    (project / "game.js").write_text("// changed\n")
    assert _wrote(engine, state, project / "game.js", bump=3) == ""
    assert len(calls) == 1
    # an unavailable browser turns it off for the run
    monkeypatch.setattr(engine, "AUTO_RENDER_MAX", 6)
    monkeypatch.setattr(engine.render_check, "render_file", lambda *a, **k: _render(status="unavailable", note="no chromium"))
    other = _state(project)
    assert _wrote(engine, other, page) == ""
    assert other.data["auto_render"]["off"] is True
    assert _wrote(engine, other, page, bump=5) == ""


def test_a_clean_page_is_quiet(engine, project, fake_render):
    _, findings = fake_render
    findings["layout"] = {"issues": {"textItems": 1}}
    assert _wrote(engine, _state(project), F.clean_page(project)) == ""


# ---- the real browser on the shared fixtures ---------------------------------------------------------------

needs_chromium = pytest.mark.skipif(R.chromium_executable() is None, reason="Chromium is not installed here")


def _real(page, tmp_path):
    render = R.render_file(page, tmp_path / "shot.png", width=1280, height=720, wait_ms=300, full_page=False,
                           timeout=20, extra_probe=True)
    assert render.status == "ok", render.note
    return R.auto_findings(render, R.ink_share(render.png))


@needs_chromium
def test_real_render_finds_each_seeded_defect_and_stays_quiet_on_the_clean_page(tmp_path):
    assert _real(F.clean_page(tmp_path / "clean"), tmp_path) == ""
    assert "scrolls" in _real(F.scrolling_page(tmp_path / "scroll"), tmp_path)
    assert "cut off by its own box" in _real(F.clipped_text_page(tmp_path / "clip"), tmp_path)
    assert "blank" in _real(F.blank_canvas_page(tmp_path / "blank"), tmp_path)
