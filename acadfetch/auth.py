"""Repository tokens, from the environment or a one-time OAuth login.

Putting a token in ``--header`` leaks it into shell history and into every
``ps`` on the box. Each adapter instead declares the variable it reads, and the
token is attached per-source so it never travels to a host that has no business
seeing it.

Mendeley Data has a one-time ``acadfetch mendeley-login`` that walks the OAuth
authorization-code grant and keeps the refresh token in the user configuration
directory, mode 0600. An app token from client credentials is the fallback; it
can read open records but, having no user behind it, not confidential ones.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import consts
from .errors import AuthError

# source name -> variable that holds its token
TOKEN_ENV = {
    "zenodo": "ZENODO_TOKEN",
    "mendeley": "MENDELEY_TOKEN",
}

AUTHORIZE = "https://api.mendeley.com/oauth/authorize"
TOKEN_URL = "https://api.mendeley.com/oauth/token"
#: Registered on the documented Mendeley app. Port 80 keeps the URI exact: the
#: authorization server compares the string, and a different port is rejected.
REDIRECT = "http://localhost"
SCOPE = "all"
#: Refresh this many seconds before the server-side expiry.
MARGIN = 120.0


def store_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "acadfetch" / "mendeley.json"


#: Module-level so tests can point it at a temporary file.
STORE = store_path()


@dataclass(frozen=True)
class Token:
    source: str
    value: str
    env: str = ""
    #: ``env``, ``store`` or ``app``; appears in the manifest and the auth line.
    origin: str = "env"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.value}"}

    @property
    def hint(self) -> str:
        """Enough to tell two tokens apart, not enough to use one."""
        return f"…{self.value[-4:]}" if len(self.value) > 8 else "…"

    def __str__(self) -> str:
        if self.env:
            return f"${self.env} ({self.hint})"
        where = "mendeley-login" if self.origin == "store" else "client credentials"
        return f"{where} ({self.hint})"


# -- the store -------------------------------------------------------------


def _read_store() -> dict:
    try:
        payload = json.loads(STORE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_store(payload: Mapping) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    temp = STORE.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(payload), indent=1), "utf-8")
    if os.name != "nt":
        temp.chmod(0o600)
    os.replace(temp, STORE)


def forget() -> bool:
    """Delete the stored refresh token. ``True`` when there was one."""
    try:
        STORE.unlink()
    except FileNotFoundError:
        return False
    return True


# -- the HTTP side ---------------------------------------------------------


def _post_token(data: dict, client_id: str, client_secret: str = "") -> dict:
    body = urllib.parse.urlencode(data).encode()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": consts.USER_AGENT,
    }
    if client_secret:
        pair = f"{client_id}:{client_secret}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
    else:
        body = urllib.parse.urlencode({**data, "client_id": client_id}).encode()
    request = urllib.request.Request(TOKEN_URL, data=body, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read(300).decode("utf-8", "replace")
        raise AuthError(f"token endpoint refused: HTTP {exc.code} {detail}".strip()) from exc
    except (OSError, ValueError) as exc:
        raise AuthError(f"could not reach the token endpoint: {exc}") from exc
    if not payload.get("access_token"):
        raise AuthError("the token endpoint returned no access_token")
    return payload


def _stored(stored: dict, payload: dict, client_id: str, client_secret: str) -> Token:
    access = str(payload["access_token"])
    refresh = str(payload.get("refresh_token") or stored.get("refresh_token") or "")
    expires = int(time.time() + float(payload.get("expires_in") or 3600) - MARGIN)
    _write_store(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh,
            "access_token": access,
            "expires_at": expires,
        }
    )
    return Token(source="mendeley", value=access, origin="store")


def _refresh(stored: dict, client_id: str, client_secret: str) -> Token:
    payload = _post_token(
        {"grant_type": "refresh_token", "refresh_token": stored["refresh_token"]},
        client_id,
        client_secret,
    )
    return _stored(stored, payload, client_id, client_secret)


def _app_token(client_id: str, client_secret: str) -> Token:
    payload = _post_token(
        {"grant_type": "client_credentials", "scope": SCOPE}, client_id, client_secret
    )
    value = str(payload["access_token"])
    return Token(source="mendeley", value=value, origin="app")


# -- the login flow --------------------------------------------------------


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


class _Callback(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # noqa: ANN002, ANN003
        pass

    def do_GET(self) -> None:  # noqa: N802
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if "code" in query or "error" in query:
            # A favicon request must not overwrite a real callback.
            server = self.server
            assert isinstance(server, _Server)
            server.result = {key: values[0] for key, values in query.items() if values}
            server.done.set()
        body = (
            b"<!doctype html><title>acadfetch</title>"
            b"<p>acadfetch: login received. You can close this tab.</p>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6

    result: dict | None = None
    done: threading.Event
    daemon_threads = True

    def server_bind(self) -> None:
        # ``localhost`` may resolve to ::1 or 127.0.0.1; accept either.
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class _Server4(_Server):
    address_family = socket.AF_INET

    def server_bind(self) -> None:
        ThreadingHTTPServer.server_bind(self)


def _listen(port: int) -> _Server:
    try:
        server = _Server(("::", port), _Callback)
    except OSError:
        server = _Server4(("127.0.0.1", port), _Callback)
    server.done = threading.Event()
    return server


def login(
    client_id: str,
    client_secret: str = "",
    redirect: str = REDIRECT,
    port: int = 80,
    timeout: float = 300.0,
    open_browser: bool = True,
    notify=print,  # noqa: ANN001
) -> Token:
    """Run the authorization-code grant once and store the refresh token."""
    if not client_id:
        raise AuthError("a Mendeley client id is required (--client-id or $MENDELEY_CLIENT_ID)")

    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(24)
    url = (
        AUTHORIZE
        + "?"
        + urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": SCOPE,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    )

    try:
        server = _listen(port)
    except OSError as exc:
        raise AuthError(f"cannot listen on port {port}: {exc}") from exc
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        notify(url)
        if open_browser:
            webbrowser.open(url)
        if not server.done.wait(timeout):
            raise AuthError(f"no callback within {timeout:.0f}s")
        result = server.result or {}
    finally:
        server.shutdown()
        server.server_close()

    if result.get("error"):
        raise AuthError(f"authorization was refused: {result.get('error')}")
    if result.get("state") != state:
        raise AuthError("the callback state did not match (an older login tab?); try again")
    code = result.get("code")
    if not code:
        raise AuthError("the callback carried no code")

    payload = _post_token(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "code_verifier": verifier,
        },
        client_id,
        client_secret,
    )
    return _stored({}, payload, client_id, client_secret)


# -- what the client asks for ---------------------------------------------


def _from_store(env: Mapping[str, str]) -> Token | None:
    stored = _read_store()
    if not stored:
        return None
    client_id = env.get("MENDELEY_CLIENT_ID") or str(stored.get("client_id") or "")
    secret = env.get("MENDELEY_CLIENT_SECRET") or str(stored.get("client_secret") or "")
    access = str(stored.get("access_token") or "")
    if access and float(stored.get("expires_at") or 0) > time.time():
        return Token(source="mendeley", value=access, origin="store")
    if client_id and stored.get("refresh_token"):
        try:
            return _refresh(stored, client_id, secret)
        except AuthError as exc:
            print(f"acadfetch: {exc}; continuing without a Mendeley token", file=sys.stderr)
    return None


def _from_client_credentials(env: Mapping[str, str]) -> Token | None:
    client_id = (env.get("MENDELEY_CLIENT_ID") or "").strip()
    secret = (env.get("MENDELEY_CLIENT_SECRET") or "").strip()
    if not client_id or not secret:
        return None
    try:
        return _app_token(client_id, secret)
    except AuthError as exc:
        print(f"acadfetch: {exc}; continuing without a Mendeley token", file=sys.stderr)
    return None


def load(environ: Mapping[str, str] | None = None) -> dict[str, Token]:
    """Collect every token the environment or the store provides, by source."""
    env = os.environ if environ is None else environ
    found: dict[str, Token] = {}
    for source, name in TOKEN_ENV.items():
        value = (env.get(name) or "").strip()
        if value:
            found[source] = Token(source=source, value=value, env=name)
    if "mendeley" not in found:
        token = _from_store(env) or _from_client_credentials(env)
        if token is not None:
            found["mendeley"] = token
    return found


def headers(tokens: Mapping[str, Token], source: str | None) -> dict[str, str]:
    token = tokens.get(source or "")
    return token.headers if token else {}


def describe(tokens: Mapping[str, Token], source: str | None) -> str:
    token = tokens.get(source or "")
    if token is None:
        return ""
    return f"token from {token}"
