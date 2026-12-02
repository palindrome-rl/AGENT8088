"""An image the model server could not read is dropped and the call retried, instead of ending the run.

One run in our tests ended with no answer on "the image could not be read". The server takes images, so this is not a
per-request limit and not a model without image input: only that image is removed, with a note, and the model keeps
its image input.
"""
import json

from tests.test_image_context_limits import CALL, _images_in, _png, workspace  # noqa: F401


class _UnreadableImage(Exception):
    pass


def _unreadable_once(replies, seen, failures=1):
    state = {"left": failures}

    def completion(messages, *_args, **_kwargs):
        seen.append([json.loads(json.dumps(m)) for m in messages])
        if _images_in(messages) and state["left"]:
            state["left"] -= 1
            raise _UnreadableImage("Error code: 400 - {'error': {'message': 'the image could not be read', 'code': 400}}")
        answered = sum(1 for s in seen) - (failures - state["left"])
        text = replies[min(answered - 1, len(replies) - 1)]
        message = type("Message", (), {"content": text})()
        choice = type("Choice", (), {"message": message, "finish_reason": "stop"})()
        return type("Response", (), {"choices": [choice]})()
    return completion


def test_the_unreadable_image_is_dropped_and_the_run_goes_on(engine, workspace, monkeypatch):  # noqa: F811
    _png(workspace / "shot.png", (64, 64))
    seen = []
    replies = [CALL.format(name="shot.png"), "The page looked fine from its text."]
    monkeypatch.setattr(engine, "_create_completion_with_fallback", _unreadable_once(replies, seen))
    monkeypatch.setattr(engine, "_model_accepts_images", lambda: True)
    engine._model_vision_cache.clear()
    trace = []
    answer = engine.run_agent([{"role": "user", "content": "Look at the picture."}], max_turns=8,
                              tools_def=[], allowed_tools={"view_image"}, system_prompt="",
                              memory_capture=False, trace=trace)
    assert answer.startswith("The page looked fine from its text."), answer
    assert _images_in(seen[-1]) == 0
    assert any("could not be read by the model server" in str(m.get("content")) for m in seen[-1])
    assert any(step["type"] == "image_unreadable" for step in trace)
    assert engine._model_key() not in engine._model_vision_cache   # the model still takes images


def test_the_patterns_do_not_catch_limits_or_missing_image_input(engine):
    assert engine._image_unreadable_error("400: the image could not be read")
    assert engine._image_unreadable_error("cannot identify image file <_io.BytesIO object>")
    assert engine._image_unreadable_error("Failed to load image: invalid header")
    assert not engine._image_unreadable_error("At most 1 image(s) may be provided in one prompt")
    assert not engine._image_unreadable_error("This model does not support image input")
    assert not engine._image_unreadable_error("maximum context length exceeded")


def test_only_the_newest_message_loses_its_image(engine):
    older = {"role": "user", "content": [{"type": "text", "text": "old"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}
    newer = {"role": "user", "content": [{"type": "text", "text": "new"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,BB"}}]}
    messages = [older, {"role": "assistant", "content": "x"}, newer]
    assert engine._drop_newest_images(messages) == 1
    assert isinstance(older["content"], list)
    assert newer["content"].startswith("new") and "could not be read" in newer["content"]
