"""OpenRouter's OAuth PKCE flow: sign in and receive an API key, nothing to paste.

https://openrouter.ai/docs/guides/overview/auth/oauth
"""
import base64
import hashlib
import secrets
from urllib.parse import urlencode

import requests

AUTHORIZE_URL = "https://openrouter.ai/auth"
EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"


class OpenRouterError(Exception):
    """The code could not be exchanged for a key."""


def new_attempt() -> tuple[str, str]:
    """Return a fresh (code_verifier, state) pair for one sign-in attempt."""
    return secrets.token_urlsafe(64), secrets.token_urlsafe(32)


def authorize_url(callback_url: str, verifier: str, state: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return AUTHORIZE_URL + "?" + urlencode({
        "callback_url": callback_url,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "key_label": "Job Squire",
    })


def exchange_code(code: str, verifier: str) -> str:
    """Trade the one-time code for the user's API key."""
    try:
        r = requests.post(EXCHANGE_URL, timeout=20, allow_redirects=False, json={
            "code": code, "code_verifier": verifier, "code_challenge_method": "S256",
        })
    except requests.RequestException as e:
        raise OpenRouterError(f"could not reach OpenRouter ({e.__class__.__name__})") from e
    if r.status_code != 200:
        raise OpenRouterError(f"OpenRouter refused the request (HTTP {r.status_code})")
    try:
        key = r.json().get("key")
    except (ValueError, AttributeError):
        key = None
    if not isinstance(key, str) or not key:
        raise OpenRouterError("OpenRouter's reply did not contain a key")
    return key
