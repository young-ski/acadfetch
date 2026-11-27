from __future__ import annotations

import base64
import hashlib
import json
import socket
import threading
import urllib.parse
import urllib.request

import pytest

from acadfetch import auth, manifest
from acadfetch.client import Client
from acadfetch.errors import AuthError
from acadfetch.sources.base import File, Record

TOKEN = "zenodo-super-secret-1234"


def test_load_empty():
    assert auth.load({}) == {}


def test_load_reads_known_variables():
    tokens = auth.load({"ZENODO_TOKEN": TOKEN})
    assert set(tokens) == {"zenodo"}
    assert tokens["zenodo"].env == "ZENODO_TOKEN"


def test_load_strips_whitespace_and_ignores_blank():
    assert auth.load({"ZENODO_TOKEN": "   "}) == {}
    assert auth.load({"ZENODO_TOKEN": f"  {TOKEN}\n"})["zenodo"].value == TOKEN


def test_hint_does_not_leak_the_body():
    token = auth.load({"ZENODO_TOKEN": TOKEN})["zenodo"]
    assert token.hint == "…1234"
    assert TOKEN not in token.hint
    assert TOKEN not in str(token)


def test_hint_on_short_token():
    assert auth.load({"ZENODO_TOKEN": "abc"})["zenodo"].hint == "…"


def test_headers_are_bearer():
    tokens = auth.load({"ZENODO_TOKEN": TOKEN})
    assert auth.headers(tokens, "zenodo") == {"Authorization": f"Bearer {TOKEN}"}


def test_headers_empty_for_other_or_unknown_sources():
    tokens = auth.load({"ZENODO_TOKEN": TOKEN})
    assert auth.headers(tokens, "arxiv") == {}
    assert auth.headers(tokens, None) == {}


def test_describe_mentions_variable_only():
    tokens = auth.load({"ZENODO_TOKEN": TOKEN})
    text = auth.describe(tokens, "zenodo")
    assert "ZENODO_TOKEN" in text and "1234" in text and TOKEN not in text


# -- client wiring --------------------------------------------------------


def _client(**kw) -> Client:
    tokens = auth.load({"ZENODO_TOKEN": TOKEN})
    return Client(
        rate=100,
        auth={source: token.headers for source, token in tokens.items()},
        **kw,
    )


def test_client_attaches_token_for_matching_source():
    client = _client()
    client.source = "zenodo"
    req = client._request("https://zenodo.org/api/records/1")
    assert req.get_header("Authorization") == f"Bearer {TOKEN}"


def test_client_omits_token_for_other_sources():
    client = _client()
    client.source = "arxiv"
    assert client._request("https://arxiv.org/abs/1").get_header("Authorization") is None
    client.source = None
    assert client._request("https://example.org/x").get_header("Authorization") is None


def test_explicit_header_beats_token():
    client = _client(headers={"Authorization": "Bearer manual-9999"})
    client.source = "zenodo"
    assert (
        client._request("https://zenodo.org/x").get_header("Authorization") == "Bearer manual-9999"
    )


def test_client_still_sets_user_agent_with_token():
    client = _client()
    client.source = "zenodo"
    assert "acadfetch" in client._request("https://zenodo.org/x").get_header("User-agent")


def test_token_never_reaches_the_manifest(tmp_path):
    tokens = auth.load({"ZENODO_TOKEN": TOKEN})
    record = Record(source="zenodo", target="zenodo:1", files=[File("https://zenodo.org/f", "f")])
    payload = manifest.build(record, [], tokens["zenodo"])
    text = json.dumps(payload)
    assert payload["auth"] == {"env": "ZENODO_TOKEN", "origin": "env", "hint": "…1234"}
    assert TOKEN not in text


def test_manifest_auth_is_null_without_token():
    record = Record(source="zenodo", target="zenodo:1", files=[])
    assert manifest.build(record, [])["auth"] is None


# -- the token store -------------------------------------------------------

STORE_TOKEN = {"client_id": "cid", "client_secret": "sec", "refresh_token": "r1"}


def test_the_store_round_trips():
    auth._write_store({"refresh_token": "r", "access_token": "a", "expires_at": 9e12})
    assert auth._read_store()["refresh_token"] == "r"


def test_a_live_stored_token_is_used_without_refreshing(monkeypatch):
    monkeypatch.setattr(auth, "_post_token", pytest.fail)
    auth._write_store({**STORE_TOKEN, "access_token": "live", "expires_at": 9e12})
    tokens = auth.load({})
    assert tokens["mendeley"].value == "live"
    assert tokens["mendeley"].origin == "store"


def test_an_expired_stored_token_is_refreshed(monkeypatch):
    calls = []

    def fake_post(data, client_id, secret=""):
        calls.append((data, client_id, secret))
        return {"access_token": "fresh", "refresh_token": "r2", "expires_in": 3600}

    monkeypatch.setattr(auth, "_post_token", fake_post)
    auth._write_store({**STORE_TOKEN, "access_token": "stale", "expires_at": 0})

    assert auth.load({})["mendeley"].value == "fresh"
    assert calls[0][0] == {"grant_type": "refresh_token", "refresh_token": "r1"}
    assert calls[0][1:] == ("cid", "sec")
    assert auth._read_store()["refresh_token"] == "r2"


def test_a_failed_refresh_warns_and_is_tolerated(monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise AuthError("token endpoint refused")

    monkeypatch.setattr(auth, "_post_token", boom)
    auth._write_store({**STORE_TOKEN, "access_token": "stale", "expires_at": 0})

    assert "mendeley" not in auth.load({})
    assert "continuing without a Mendeley token" in capsys.readouterr().err


def test_client_credentials_are_the_fallback(monkeypatch):
    monkeypatch.setattr(
        auth, "_post_token", lambda data, client_id, secret="": {"access_token": "app-token"}
    )
    tokens = auth.load({"MENDELEY_CLIENT_ID": "cid", "MENDELEY_CLIENT_SECRET": "sec"})
    assert tokens["mendeley"].origin == "app"


def test_no_credentials_means_no_mendeley_token(monkeypatch):
    monkeypatch.setattr(auth, "_post_token", pytest.fail)
    assert "mendeley" not in auth.load({})


def test_the_environment_token_beats_the_store(monkeypatch):
    monkeypatch.setattr(auth, "_post_token", pytest.fail)
    auth._write_store({**STORE_TOKEN, "access_token": "stored", "expires_at": 9e12})
    tokens = auth.load({"MENDELEY_TOKEN": "  manual-token-123  "})
    assert tokens["mendeley"].value == "manual-token-123"
    assert tokens["mendeley"].env == "MENDELEY_TOKEN"


def test_forget_reports_whether_it_removed_anything():
    assert auth.forget() is False
    auth._write_store({"refresh_token": "r"})
    assert auth.forget() is True
    assert auth._read_store() == {}


# -- the login flow --------------------------------------------------------


def test_pkce_is_well_formed():
    verifier, challenge = auth._pkce()
    assert 43 <= len(verifier) <= 128
    digest = hashlib.sha256(verifier.encode()).digest()
    assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _browser(port: int, extra: dict | None = None):  # noqa: ANN202
    def open_(url: str) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        params = {"code": "auth-code", "state": query["state"][0], **(extra or {})}
        target = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode(params)
        threading.Thread(target=lambda: urllib.request.urlopen(target, timeout=5).read()).start()

    return open_


def test_login_stores_the_refresh_token(monkeypatch):
    port = _free_port()
    calls = []

    def fake_post(data, client_id, secret=""):
        calls.append(data)
        return {"access_token": "acc", "refresh_token": "ref", "expires_in": 3600}

    monkeypatch.setattr(auth, "_post_token", fake_post)
    monkeypatch.setattr(auth.webbrowser, "open", _browser(port))

    token = auth.login("cid", "sec", f"http://localhost:{port}", port=port, timeout=5)

    assert token.value == "acc"
    assert calls[0]["grant_type"] == "authorization_code"
    assert calls[0]["code"] == "auth-code"
    assert calls[0]["code_verifier"]
    assert auth._read_store()["refresh_token"] == "ref"


def test_login_rejects_a_foreign_state(monkeypatch):
    port = _free_port()
    monkeypatch.setattr(
        auth, "_post_token", lambda data, client_id, secret="": {"access_token": "acc"}
    )
    monkeypatch.setattr(auth.webbrowser, "open", _browser(port, {"state": "wrong"}))

    with pytest.raises(AuthError, match="state"):
        auth.login("cid", "", f"http://localhost:{port}", port=port, timeout=5)


def test_login_reports_a_refusal(monkeypatch):
    port = _free_port()
    monkeypatch.setattr(auth.webbrowser, "open", _browser(port, {"error": "access_denied"}))

    with pytest.raises(AuthError, match="access_denied"):
        auth.login("cid", "", f"http://localhost:{port}", port=port, timeout=5)


def test_login_needs_a_client_id(monkeypatch):
    monkeypatch.setattr(auth, "_post_token", pytest.fail)
    with pytest.raises(AuthError, match="client id"):
        auth.login("")
