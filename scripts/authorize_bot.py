#!/usr/bin/env python3
"""One-time interactive OAuth authorization of the ORCA AI bot user (orcabot@orcarehab.com).

Installed-app / loopback-redirect flow with PKCE (RFC 7636), ``access_type=offline`` and
``prompt=consent`` so Google returns a refresh token. Run it LOCALLY by an administrator who
can sign in as the bot account. Not domain-wide delegation.

Output contract (safe by default):

* Human-readable messages go to **stderr**.
* The secret JSON (client_id, client_secret, refresh_token, ...) goes to **stdout** only when
  stdout is a pipe (or with ``--print-to-terminal``), so it can be streamed straight into
  Secret Manager without touching disk::

      python scripts/authorize_bot.py --client-secrets ~/Downloads/client_secret.json \\
        | gcloud secrets versions add orca-ai-bot-oauth --data-file=-

* Nothing is written to disk. ``--write-secret-manager projects/P/secrets/S`` (explicit opt-in)
  adds a Secret Manager version via the google-cloud-secret-manager library using the
  operator's Application Default Credentials. The script never shells out to gcloud.

The script verifies that the account that granted consent is exactly ``--bot-email``
(``email`` + ``email_verified`` + ``hd`` claims of the returned ID token) and that every
required scope was granted; otherwise it exits non-zero and outputs nothing.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import secrets
import sys
import threading
import urllib.parse
import webbrowser
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 - endpoint URL
DEFAULT_BOT_EMAIL = "orcabot@orcarehab.com"

# Keep in sync with app/integrations/google_auth/scopes.py (imported when available).
try:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.integrations.google_auth.scopes import BOT_SCOPES as _BOT_SCOPES

    DEFAULT_SCOPES: tuple[str, ...] = tuple(_BOT_SCOPES)
except Exception:  # pragma: no cover - script used standalone
    DEFAULT_SCOPES = (
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/calendar.events",
        "https://www.googleapis.com/auth/meetings.space.readonly",
        "https://www.googleapis.com/auth/documents.readonly",
        "https://www.googleapis.com/auth/gmail.send",
    )


class AuthorizationFailed(Exception):
    pass


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


# ---------------------------------------------------------------------------- pure helpers
@dataclass(frozen=True)
class Pkce:
    verifier: str
    challenge: str


def make_pkce() -> Pkce:
    verifier = secrets.token_urlsafe(64)[:96]  # 43..128 chars, unreserved alphabet
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return Pkce(verifier, challenge)


def build_auth_url(*, client_id: str, redirect_uri: str, scopes: Sequence[str], state: str,
                   code_challenge: str, login_hint: str) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "access_type": "offline",
        "prompt": "consent",
        "login_hint": login_hint,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "include_granted_scopes": "false",
    }
    return f"{AUTH_URI}?{urllib.parse.urlencode(params)}"


def load_client_secrets(path: Path) -> tuple[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    section = data.get("installed")
    if not isinstance(section, dict):
        raise AuthorizationFailed(
            "client secrets must be for an OAuth client of type 'Desktop app' ('installed')")
    cid, csecret = section.get("client_id"), section.get("client_secret")
    if not cid or not csecret:
        raise AuthorizationFailed("client secrets file is missing client_id/client_secret")
    return str(cid), str(csecret)


def decode_jwt_claims(token: str) -> dict[str, Any]:
    """Decode (without verifying) the claims of an ID token received directly from Google's
    token endpoint over TLS (OpenID Connect Core §3.1.3.7 permits skipping signature
    validation in this case)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError) as exc:
        raise AuthorizationFailed("ID token could not be decoded") from exc
    if not isinstance(claims, dict):
        raise AuthorizationFailed("ID token claims are not an object")
    return claims


def verify_token_response(body: dict[str, Any], *, bot_email: str, client_id: str,
                          required_scopes: Sequence[str]) -> str:
    """Validate the token endpoint response; return the refresh token."""
    refresh = body.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise AuthorizationFailed(
            "No refresh_token returned. Revoke the app's access for the bot account at "
            "https://myaccount.google.com/permissions and retry (prompt=consent is set).")
    id_token = body.get("id_token")
    if not isinstance(id_token, str):
        raise AuthorizationFailed("No id_token returned (the 'openid' scope is required)")
    claims = decode_jwt_claims(id_token)
    if claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        raise AuthorizationFailed("Unexpected ID token issuer")
    if claims.get("aud") != client_id:
        raise AuthorizationFailed("ID token audience does not match the OAuth client")
    email = str(claims.get("email", "")).lower()
    if email != bot_email.lower():
        raise AuthorizationFailed(
            f"Consent was granted by {email or 'an unknown account'}, not {bot_email}. "
            "Sign in as the bot account and retry.")
    if claims.get("email_verified") is not True:
        raise AuthorizationFailed("Bot email is not verified")
    domain = bot_email.split("@", 1)[1].lower()
    if str(claims.get("hd", "")).lower() != domain:
        raise AuthorizationFailed(f"Bot account is not a managed {domain} Workspace account")
    granted = set(str(body.get("scope", "")).split())
    missing = [s for s in required_scopes if s not in granted and s != "openid"]
    if missing:
        raise AuthorizationFailed(f"Scopes not granted: {', '.join(missing)}")
    return refresh


def build_secret_payload(*, client_id: str, client_secret: str, refresh_token: str,
                         bot_email: str, scopes: Sequence[str]) -> str:
    return json.dumps({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "token_uri": TOKEN_URI,
        "bot_email": bot_email,
        "scopes": list(scopes),
    }, sort_keys=True)


# ---------------------------------------------------------------------------- loopback server
class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    result: dict[str, str] = {}  # noqa: RUF012 - replaced per run
    done = threading.Event()

    def do_GET(self) -> None:
        query = urllib.parse.urlparse(self.path).query
        params = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        if "code" not in params and "error" not in params:
            self.send_response(404)
            self.end_headers()
            return
        type(self).result = params
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ORCA AI bot authorization received. You can close this tab.\n")
        type(self).done.set()

    def log_message(self, format: str, *args: Any) -> None:  # silence (URL holds the code)
        return


def run_loopback_flow(*, client_id: str, client_secret: str, scopes: Sequence[str],
                      bot_email: str, port: int, open_browser: bool, timeout: float
                      ) -> dict[str, Any]:
    _CallbackHandler.result = {}
    _CallbackHandler.done = threading.Event()
    server = http.server.HTTPServer(("127.0.0.1", port), _CallbackHandler)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}"
    pkce = make_pkce()
    state = secrets.token_urlsafe(24)
    url = build_auth_url(client_id=client_id, redirect_uri=redirect_uri, scopes=scopes,
                         state=state, code_challenge=pkce.challenge, login_hint=bot_email)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        eprint(f"\nSign in as {bot_email} and grant access:\n\n  {url}\n")
        if open_browser:
            webbrowser.open(url)
        if not _CallbackHandler.done.wait(timeout):
            raise AuthorizationFailed("Timed out waiting for the OAuth redirect")
    finally:
        server.shutdown()
        server.server_close()
    result = _CallbackHandler.result
    if result.get("error"):
        raise AuthorizationFailed(f"Authorization was not granted: {result['error']}")
    if not secrets.compare_digest(result.get("state", ""), state):
        raise AuthorizationFailed("OAuth state mismatch (possible CSRF); aborting")
    resp = httpx.post(TOKEN_URI, data={
        "grant_type": "authorization_code",
        "code": result["code"],
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "code_verifier": pkce.verifier,
    }, timeout=30)
    if resp.status_code != 200:
        raise AuthorizationFailed(f"Token exchange failed (HTTP {resp.status_code})")
    body = resp.json()
    if not isinstance(body, dict):
        raise AuthorizationFailed("Unexpected token response")
    return body


def write_secret_manager(secret_resource: str, payload: str) -> str:  # pragma: no cover
    from google.cloud import secretmanager

    if not secret_resource.startswith("projects/") or "/secrets/" not in secret_resource:
        raise AuthorizationFailed("--write-secret-manager expects projects/P/secrets/S")
    secret_resource = secret_resource.split("/versions/")[0]
    client = secretmanager.SecretManagerServiceClient()
    version = client.add_secret_version(
        request={"parent": secret_resource, "payload": {"data": payload.encode("utf-8")}})
    return str(version.name)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    p.add_argument("--client-secrets", type=Path, required=True,
                   help="Desktop-app OAuth client JSON downloaded from the Cloud console")
    p.add_argument("--bot-email", default=DEFAULT_BOT_EMAIL)
    p.add_argument("--scope", action="append", dest="scopes",
                   help="Override scopes (repeatable). Default: the ORCA bot scope set")
    p.add_argument("--port", type=int, default=0, help="Loopback port (default: ephemeral)")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--timeout", type=float, default=300.0)
    p.add_argument("--print-to-terminal", action="store_true",
                   help="Allow printing the secret JSON to an interactive terminal")
    p.add_argument("--write-secret-manager", metavar="SECRET_RESOURCE",
                   help="EXPLICIT opt-in: add a version to projects/P/secrets/S via ADC")
    args = p.parse_args(argv)
    scopes = tuple(args.scopes or DEFAULT_SCOPES)
    if not args.write_secret_manager and sys.stdout.isatty() and not args.print_to_terminal:
        eprint(
            "Refusing to print the refresh token to an interactive terminal.\n"
            "Run with stdout piped into Secret Manager, e.g.:\n\n"
            "  python scripts/authorize_bot.py --client-secrets CLIENT.json \\\n"
            "    | gcloud secrets versions add orca-ai-bot-oauth --data-file=-\n\n"
            "(or pass --write-secret-manager projects/PROJECT/secrets/orca-ai-bot-oauth)")
        return 3

    try:
        client_id, client_secret = load_client_secrets(args.client_secrets)
        body = run_loopback_flow(client_id=client_id, client_secret=client_secret,
                                 scopes=scopes, bot_email=args.bot_email, port=args.port,
                                 open_browser=not args.no_browser, timeout=args.timeout)
        refresh = verify_token_response(body, bot_email=args.bot_email, client_id=client_id,
                                        required_scopes=scopes)
    except AuthorizationFailed as exc:
        eprint(f"ERROR: {exc}")
        return 2
    payload = build_secret_payload(client_id=client_id, client_secret=client_secret,
                                   refresh_token=refresh, bot_email=args.bot_email,
                                   scopes=scopes)
    eprint(f"Authorized {args.bot_email} with {len(scopes)} scopes.")

    if args.write_secret_manager:
        name = write_secret_manager(args.write_secret_manager, payload)
        eprint(f"Added secret version {name}. Disable older versions after verifying.")
        return 0
    sys.stdout.write(payload)
    sys.stdout.flush()
    eprint("\nSecret JSON written to stdout. Store it ONLY in Secret Manager.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
