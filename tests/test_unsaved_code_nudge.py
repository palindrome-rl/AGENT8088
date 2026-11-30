"""A reply that writes code in the chat instead of saving it with a tool is sent back with the reason.

Small models in our tests often put a whole file, or a heredoc that would create it, in a fenced block, and
sometimes wrapped their own tool call in a fence. Nothing in a reply runs, so nothing was saved. The look-alikes
must stay quiet: a reply that quotes code it already saved, a short snippet, and a question that asks for no work.
"""
import pytest

from agent8088 import completion as c
from agent8088 import trajectory

PAGE = "```html\n" + "\n".join(f"<div id='cell{i}'>cell {i}</div>" for i in range(12)) + "\n```"
HEREDOC = "Run this:\n```bash\ncat > index.html << 'EOF'\n<html></html>\nEOF\n```"
FENCED_CALL = '```\n✿FUNCTION✿: write_file\n✿ARGS✿: {"path": "game.js", "content": "x"}\n```'
SNIPPET = "Use this:\n```js\nconst x = 1;\n```"


@pytest.fixture
def eng(engine, tmp_path):
    engine.PROJECT_ROOT = tmp_path
    engine.ARTIFACTS_ROOT = tmp_path / "artifacts"
    engine.COMPLETION_SMOKE_TEST = "off"
    engine.DISPOSABLE_CONTAINER = False
    return engine


def _state(root):
    return trajectory.TrajectoryState({}, goal="g", message_count=1, workspace=str(root))


@pytest.mark.parametrize("reply", [PAGE, HEREDOC, FENCED_CALL])
def test_code_meant_to_be_saved_is_detected(reply):
    assert c.unsaved_code_blocks(reply)


@pytest.mark.parametrize("reply", [SNIPPET, "Done. The page is in index.html.", ""])
def test_short_snippets_and_prose_are_not(reply):
    assert not c.unsaved_code_blocks(reply)


def test_code_in_the_reply_with_nothing_written_is_sent_back(eng, tmp_path):
    t = _state(tmp_path)
    nudge = eng._next_completion_nudge(c.ContinuationBudget(limit=3), t, reply="Save this as index.html\n" + PAGE,
                                       request="Build a tile game page", depth=0)
    assert nudge is not None and nudge.kind == "unsaved_code"
    assert "nothing was saved" in nudge.text and "write_file" in nudge.text


def test_code_already_in_a_written_file_is_not_sent_back(eng, tmp_path):
    t = _state(tmp_path)
    page = tmp_path / "index.html"
    page.write_text(PAGE.split("\n", 1)[1].rsplit("```", 1)[0], encoding="utf-8")
    op = t.before_tool("write_file")
    t.after_tool(op, "wrote", failed=False, blocked=False, mutated=True, path=str(page))
    assert not eng._reply_has_unsaved_code(t, "Here is what I saved:\n" + PAGE, "Build a tile game page",
                                           t.landed_paths())


def test_a_question_is_not_sent_back(eng, tmp_path):
    t = _state(tmp_path)
    assert not eng._reply_has_unsaved_code(t, PAGE, "How do I center a div?", [])


def test_asked_at_most_twice_a_request(eng, tmp_path):
    t = _state(tmp_path)
    asks = [eng._reply_has_unsaved_code(t, PAGE, "Build a tile game page", []) for _ in range(4)]
    assert asks == [True, True, False, False]
