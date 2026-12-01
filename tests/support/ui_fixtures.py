"""Small pages and recorded payloads that the harness-robustness checks are tested against.

Nothing here is specific to one kind of task: each page is a plain HTML page with one known property (clean, a script that was
never written, a script that does not parse, two scripts that declare the same name, a page that scrolls, text that spills out of
its box, a canvas nothing draws on), so a check can be shown to find its defect and to stay quiet on the clean pages.

Each builder writes into a folder and returns the page path.
"""
from __future__ import annotations

from pathlib import Path

CLEAN_SCRIPT = (
    "const canvas = document.getElementById('c');\n"
    "const ctx = canvas.getContext('2d');\n"
    "function frame() {\n"
    "  ctx.fillStyle = '#246';\n"
    "  ctx.fillRect(0, 0, canvas.width, canvas.height);\n"
    "  ctx.fillStyle = '#fc0';\n"
    "  ctx.fillRect(20, 20, 60, 40);\n"
    "  requestAnimationFrame(frame);\n"
    "}\n"
    "frame();\n")

_PAGE = ('<!doctype html><html><head><meta charset="utf-8"><title>t</title>'
         '<style>html,body{margin:0;height:100%;overflow:hidden}canvas{display:block}</style></head>'
         '<body><canvas id="c" width="320" height="200"></canvas>{scripts}</body></html>')


def _page(folder: Path, scripts: str, name: str = "index.html") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(_PAGE.replace("{scripts}", scripts), encoding="utf-8")
    return path


def clean_page(folder: Path) -> Path:
    """A page and a local script, both fine."""
    (folder).mkdir(parents=True, exist_ok=True)
    (folder / "game.js").write_text(CLEAN_SCRIPT, encoding="utf-8")
    return _page(folder, '<script src="game.js"></script>')


def missing_script_page(folder: Path) -> Path:
    """The page points at game.js and style.css; neither was ever written."""
    return _page(folder, '<link rel="stylesheet" href="style.css"><script src="game.js"></script>')


def syntax_error_page(folder: Path) -> Path:
    """A local script that does not parse (an unclosed call)."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "game.js").write_text(CLEAN_SCRIPT.replace("frame();\n", "frame(;\n"), encoding="utf-8")
    return _page(folder, '<script src="game.js"></script>')


def duplicate_declaration_pages(folder: Path) -> Path:
    """Two classic scripts of one page both declare `const WIDTH`: the second fails at load with a SyntaxError."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "constants.js").write_text("const WIDTH = 320;\nconst HEIGHT = 200;\n", encoding="utf-8")
    (folder / "game.js").write_text("const WIDTH = 640;\n" + CLEAN_SCRIPT, encoding="utf-8")
    return _page(folder, '<script src="constants.js"></script><script src="game.js"></script>')


def module_scripts_page(folder: Path) -> Path:
    """The same repeated name in two *module* scripts is fine: each module has its own scope."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "a.js").write_text("const WIDTH = 1;\n", encoding="utf-8")
    (folder / "b.js").write_text("const WIDTH = 2;\n", encoding="utf-8")
    return _page(folder, '<script type="module" src="a.js"></script><script type="module" src="b.js"></script>')


def scrolling_page(folder: Path) -> Path:
    """Content taller than the window with the default overflow: a vertical scrollbar."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "index.html"
    path.write_text('<!doctype html><html><head><meta charset="utf-8"><title>t</title></head>'
                    '<body style="margin:0"><div style="height:2400px;background:#ddd">tall</div></body></html>',
                    encoding="utf-8")
    return path


def clipped_text_page(folder: Path) -> Path:
    """A fixed-size box whose text is wider than the box and is cut off."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "index.html"
    path.write_text('<!doctype html><html><head><meta charset="utf-8"><title>t</title></head>'
                    '<body style="margin:0"><div id="box" style="width:80px;height:20px;overflow:hidden;white-space:nowrap">'
                    'This sentence is far too long for its box</div></body></html>', encoding="utf-8")
    return path


def blank_canvas_page(folder: Path) -> Path:
    """A canvas that nothing ever draws on."""
    return _page(folder, "<script>var ctx = document.getElementById('c').getContext('2d');</script>")


# Argument text as models actually sent it (shortened; recorded from failed runs). Each is what a strict JSON parse rejects.
RECORDED_BAD_ARGS = {
    # An unquoted key after a long string value.
    "unquoted_key": '{"filename": "game.js", "content": "let x = 1;\\n", mode: "overwrite"}',
    # The marker the harness prints in its own history, copied in front of the arguments.
    "marker_prefix": '✿ARGS✿: {"filename": "notes.md", "content": "hi"}',
    # Text after the closing brace.
    "trailing_text": '{"filename": "a.txt", "content": "x"} I will now continue with the next file.',
    # A single-quoted object.
    "single_quotes": "{'filename': 'a.txt', 'content': 'x'}",
    # Cut off: the closing quote and brace never arrived. Must stay a failure, never a guess.
    "cut_off": '{"filename": "game.js", "content": "let x = 1;\\nlet y = ',
}
