"""Secret redaction must not rewrite numbers or damage base64 image data (it once turned
browser_llm_min_tokens=4096 into a 'secret' and corrupted a screenshot, so the model server returned 400)."""
import base64
import os

from agent8088 import engine


def test_token_budgets_and_bare_numbers_are_not_secrets():
    values = engine.collect_secret_values({
        "browser_llm_min_tokens": "4096", "max_tokens": "20000", "api_key": "12345678", "provider.x.api_key": "sk-realsecret-abcdef",
    })
    assert values == ["sk-realsecret-abcdef"]


def test_real_secret_is_still_redacted(monkeypatch):
    monkeypatch.setattr(engine, "_SECRET_VALUES", ["sk-realsecret-abcdef"])
    assert engine._redact_secrets("key sk-realsecret-abcdef end") == "key [redacted] end"


def test_base64_payload_is_left_intact(monkeypatch):
    monkeypatch.setattr(engine, "_SECRET_VALUES", ["4096", "abcd"])
    png = base64.b64encode(os.urandom(6000) + b"\x00" * 30).decode() + "4096abcd" * 40
    url = "data:image/png;base64," + png
    out = engine._redact_secrets("see " + url + " and secret 4096 here")
    assert url in out
    assert out.endswith("and secret [redacted] here")
