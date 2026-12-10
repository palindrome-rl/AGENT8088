"""check_app: a click that only changes a WebGL canvas is a change, and an unreadable canvas is never "unchanged".

A WebGL canvas reads back blank through ``toDataURL()`` unless it was created with ``preserveDrawingBuffer``, so a page
that draws a 3D scene looked identical before and after every click and the check reported "changed nothing".
"""
import pytest

from agent8088 import app_check


@pytest.fixture
def webgl_chromium():
    """Skip when Chromium is missing or cannot create a WebGL context (some CI images have no software GL)."""
    if not app_check.chromium_available():
        pytest.skip("Chromium for Playwright is not installed")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=app_check.chromium_executable())
        try:
            page = browser.new_page()
            ok = page.evaluate("() => !!document.createElement('canvas').getContext('webgl')")
        finally:
            browser.close()
    if not ok:
        pytest.skip("this Chromium cannot create a WebGL context")


needs_webgl = pytest.mark.usefixtures("webgl_chromium")


def _scene(onclick: str, extra: str = "") -> str:
    """A page with one WebGL canvas drawn once at load and a button whose handler is ``onclick``."""
    return f"""<!doctype html><html><body>
<canvas id="c" width="200" height="200"></canvas><button id="go">Go</button>
<script>
const gl = document.getElementById('c').getContext('webgl');
let shade = 0.0;
function draw() {{ gl.clearColor(shade, 0.2, 0.4, 1); gl.clear(gl.COLOR_BUFFER_BIT); }}
draw();
document.getElementById('go').onclick = () => {{ {onclick} }};
{extra}
</script></body></html>"""


WEBGL_CHANGES = _scene("shade = 1.0; draw();")
WEBGL_DEAD = _scene("")
# The click starts a 300 ms animation drawn from requestAnimationFrame, like a turning cube.
WEBGL_ANIMATES_AFTER_CLICK = _scene(
    "const t0 = performance.now(); (function step(now){ const k = Math.min(1, (now - t0) / 300); shade = k; draw(); "
    "if (k < 1) requestAnimationFrame(step); })(t0);")
# Draws a different shade on every animation frame, whatever is clicked.
WEBGL_SELF_ANIMATING = _scene("", "(function tick(){ shade = (shade + 0.05) % 1; draw(); requestAnimationFrame(tick); })();")


def _page(tmp_path, html):
    path = tmp_path / "index.html"
    path.write_text(html, encoding="utf-8")
    return path


@needs_webgl
def test_a_click_that_only_changes_a_webgl_scene_counts_as_a_change(tmp_path):
    report = app_check.check_web_page(_page(tmp_path, WEBGL_CHANGES))
    assert report.status == app_check.PASS, report.failures
    assert not any("changed nothing" in w for w in report.warnings), report.warnings


@needs_webgl
def test_a_click_that_starts_a_webgl_animation_counts_as_a_change(tmp_path):
    report = app_check.check_web_page(_page(tmp_path, WEBGL_ANIMATES_AFTER_CLICK))
    assert report.status == app_check.PASS, report.failures


@needs_webgl
def test_a_webgl_page_whose_button_really_does_nothing_still_fails(tmp_path):
    report = app_check.check_web_page(_page(tmp_path, WEBGL_DEAD))
    assert report.failed
    assert any("changed nothing" in f for f in report.failures), report.failures


@needs_webgl
def test_a_webgl_scene_that_changes_on_its_own_is_not_called_unchanged(tmp_path):
    report = app_check.check_web_page(_page(tmp_path, WEBGL_SELF_ANIMATING))
    assert not any("changed nothing" in f for f in report.failures), report.failures


@needs_webgl
def test_when_the_canvas_cannot_be_captured_the_click_is_undecided_not_failed(tmp_path, monkeypatch):
    # Even a dead button must not be reported as "changed nothing" when the canvas could not be compared.
    monkeypatch.setattr(app_check, "_canvas_shots", lambda tab: None)
    report = app_check.check_web_page(_page(tmp_path, WEBGL_DEAD))
    assert not report.failed, report.failures
    assert any("canvas" in w and "could not be compared" in w for w in report.warnings), report.warnings


def test_the_canvas_hash_helper_returns_none_when_the_page_cannot_be_read():
    class Gone:
        def evaluate(self, *_args):
            raise RuntimeError("page closed")

    assert app_check._canvas_shots(Gone()) is None


def test_the_canvas_hash_helper_returns_an_empty_list_when_there_is_no_canvas():
    class NoCanvas:
        def evaluate(self, *_args):
            return []

    assert app_check._canvas_shots(NoCanvas()) == []
