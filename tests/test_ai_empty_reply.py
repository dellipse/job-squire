import pytest
import requests

from app import ai


class _Resp:
    ok = True

    def __init__(self, content):
        self.content_value = content

    def json(self):
        return {"choices": [{"finish_reason": "length", "message": {"content": self.content_value}}]}


@pytest.mark.parametrize("content", [None, ""])
def test_empty_reply_raises_clear_error(monkeypatch, content):
    monkeypatch.setattr(ai.requests, "post", lambda *a, **k: _Resp(content))
    with pytest.raises(requests.HTTPError, match="empty reply"):
        ai.call_openai_compat("https://example.test/v1", "k", "m", "s", "u", max_tokens=16)


def test_reply_text_is_returned(monkeypatch):
    monkeypatch.setattr(ai.requests, "post", lambda *a, **k: _Resp("OK"))
    assert ai.call_openai_compat("https://example.test/v1", "k", "m", "s", "u") == "OK"


def _fake_post(monkeypatch, replies):
    sent = []

    class _R:
        ok = True

        def __init__(self, finish, content):
            self.data = {"choices": [{"finish_reason": finish, "message": {"content": content}}]}

        def json(self):
            return self.data

    def post(*a, **k):
        sent.append((k["json"]["max_tokens"], k["timeout"]))
        return _R(*replies[len(sent) - 1])

    monkeypatch.setattr(ai.requests, "post", post)
    return sent


def test_openrouter_gets_room_and_time_to_reason(monkeypatch):
    sent = _fake_post(monkeypatch, [("stop", "OK")])
    ai.call_openai_compat("https://example.test/v1", "k", "m", "s", "u",
                          max_tokens=1024, provider="openrouter")
    assert sent == [(16000, 150)]


def test_cut_off_reply_is_retried_with_a_larger_limit(monkeypatch):
    sent = _fake_post(monkeypatch, [("length", None), ("stop", "OK")])
    out = ai.call_openai_compat("https://example.test/v1", "k", "m", "s", "u",
                                max_tokens=1024, provider="groq")
    assert out == "OK"
    assert [s[0] for s in sent] == [1024, 8192]
