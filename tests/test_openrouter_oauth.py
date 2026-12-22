"""Connect with OpenRouter (OAuth PKCE). No test here touches the network."""
import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest

from app import openrouter_oauth
from app.crypto import decrypt
from app.extensions import db
from app.models import AIProviderConfig
from tests.conftest import login_admin, login_user

CONNECT = "/settings/ai/openrouter/connect"
CALLBACK = "/settings/ai/openrouter/callback"


@pytest.fixture(autouse=True)
def _no_openrouter_rows(app):
    def clear():
        with app.app_context():
            AIProviderConfig.query.filter_by(provider="openrouter").delete()
            db.session.commit()
    clear()
    yield
    clear()


def _start(client):
    resp = client.get(CONNECT)
    assert resp.status_code == 302
    url = urlsplit(resp.headers["Location"])
    assert (url.scheme, url.netloc, url.path) == ("https", "openrouter.ai", "/auth")
    return {k: v[0] for k, v in parse_qs(url.query).items()}


def _rows(app):
    with app.app_context():
        return [(decrypt(app.config["SECRET_KEY"], p.api_key_enc), p.model)
                for p in AIProviderConfig.query.filter_by(provider="openrouter")]


def test_round_trip_saves_the_key(app, client, monkeypatch):
    login_admin(client)
    params = _start(client)
    seen = {}

    def fake_exchange(code, verifier):
        seen.update(code=code, verifier=verifier)
        return "sk-or-test"

    monkeypatch.setattr(openrouter_oauth, "exchange_code", fake_exchange)
    client.get(f"{CALLBACK}?code=abc&state={params['state']}")

    digest = hashlib.sha256(seen["verifier"].encode()).digest()
    assert params["code_challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert seen["code"] == "abc"
    assert _rows(app) == [("sk-or-test", "openrouter/free")]


@pytest.mark.parametrize("state", ["wrong", "", "%C3%A9"])
def test_bad_state_saves_nothing(app, client, monkeypatch, state):
    login_admin(client)
    _start(client)
    monkeypatch.setattr(openrouter_oauth, "exchange_code",
                        lambda *a: pytest.fail("must not exchange"))
    assert client.get(f"{CALLBACK}?code=abc&state={state}").status_code == 302
    assert _rows(app) == []


def test_callback_without_a_started_attempt_saves_nothing(app, client, monkeypatch):
    login_admin(client)
    monkeypatch.setattr(openrouter_oauth, "exchange_code",
                        lambda *a: pytest.fail("must not exchange"))
    client.get(f"{CALLBACK}?code=abc&state=x")
    assert _rows(app) == []


def test_non_admin_is_refused(client):
    login_user(client)
    assert client.get(CONNECT).status_code == 403


@pytest.mark.parametrize("status,body", [(403, {}), (200, {}), (200, []), (302, {"key": "k"})])
def test_exchange_rejects_bad_replies(monkeypatch, status, body):
    class Reply:
        status_code = status

        def json(self):
            return body

    monkeypatch.setattr(openrouter_oauth.requests, "post", lambda *a, **k: Reply())
    with pytest.raises(openrouter_oauth.OpenRouterError):
        openrouter_oauth.exchange_code("c", "v")
