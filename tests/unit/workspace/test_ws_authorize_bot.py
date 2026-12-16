"""Pure helpers of scripts/authorize_bot.py (the interactive flow itself is not exercised)."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "authorize_bot.py"


@pytest.fixture(scope="module")
def mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("authorize_bot", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    sys.modules["authorize_bot"] = m
    spec.loader.exec_module(m)
    return m


def _jwt(claims: dict[str, Any]) -> str:
    def b64(d: bytes) -> str:
        return base64.urlsafe_b64encode(d).rstrip(b"=").decode()
    return f"{b64(b'{}')}.{b64(json.dumps(claims).encode())}.sig"


CLAIMS = {"iss": "https://accounts.google.com", "aud": "cid", "email": "orcabot@orcarehab.com",
          "email_verified": True, "hd": "orcarehab.com"}


def test_pkce_and_auth_url(mod: ModuleType) -> None:
    p = mod.make_pkce()
    assert 43 <= len(p.verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(p.verifier.encode()).digest()
                                        ).rstrip(b"=").decode()
    assert p.challenge == expected
    url = mod.build_auth_url(client_id="cid", redirect_uri="http://127.0.0.1:5555",
                             scopes=mod.DEFAULT_SCOPES, state="st",
                             code_challenge=p.challenge, login_hint="orcabot@orcarehab.com")
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["access_type"] == "offline"
    assert q["prompt"] == "consent"
    assert q["code_challenge_method"] == "S256"
    assert q["login_hint"] == "orcabot@orcarehab.com"
    assert "https://www.googleapis.com/auth/meetings.space.readonly" in q["scope"]


def test_verify_token_response_ok(mod: ModuleType) -> None:
    body = {"refresh_token": "rt", "id_token": _jwt(CLAIMS),
            "scope": " ".join(mod.DEFAULT_SCOPES)}
    assert mod.verify_token_response(body, bot_email="orcabot@orcarehab.com", client_id="cid",
                                     required_scopes=mod.DEFAULT_SCOPES) == "rt"


@pytest.mark.parametrize(("override", "match"), [
    ({"email": "alex.rivera@orcarehab.com"}, "not orcabot"),
    ({"email_verified": False}, "not verified"),
    ({"hd": "gmail.com"}, "managed"),
    ({"aud": "other"}, "audience"),
    ({"iss": "https://evil.example.com"}, "issuer"),
])
def test_verify_token_response_rejects_identity(mod: ModuleType, override: dict[str, Any],
                                                match: str) -> None:
    body = {"refresh_token": "rt", "id_token": _jwt({**CLAIMS, **override}),
            "scope": " ".join(mod.DEFAULT_SCOPES)}
    with pytest.raises(mod.AuthorizationFailed, match=match):
        mod.verify_token_response(body, bot_email="orcabot@orcarehab.com", client_id="cid",
                                  required_scopes=mod.DEFAULT_SCOPES)


def test_verify_token_response_missing_refresh_or_scope(mod: ModuleType) -> None:
    with pytest.raises(mod.AuthorizationFailed, match="refresh_token"):
        mod.verify_token_response({"id_token": _jwt(CLAIMS)}, bot_email="orcabot@orcarehab.com",
                                  client_id="cid", required_scopes=())
    body = {"refresh_token": "rt", "id_token": _jwt(CLAIMS), "scope": "openid"}
    with pytest.raises(mod.AuthorizationFailed, match="Scopes not granted"):
        mod.verify_token_response(body, bot_email="orcabot@orcarehab.com", client_id="cid",
                                  required_scopes=mod.DEFAULT_SCOPES)


def test_secret_payload_matches_provider_format(mod: ModuleType) -> None:
    from app.integrations.google_auth.credentials import OAuthClientSecret

    raw = mod.build_secret_payload(client_id="cid", client_secret="cs", refresh_token="rt",
                                   bot_email="orcabot@orcarehab.com", scopes=["openid"])
    parsed = OAuthClientSecret.from_json(raw)
    assert (parsed.client_id, parsed.client_secret, parsed.refresh_token) == ("cid", "cs", "rt")


def test_load_client_secrets_requires_desktop_type(mod: ModuleType, tmp_path: Path) -> None:
    web = tmp_path / "web.json"
    web.write_text(json.dumps({"web": {"client_id": "a", "client_secret": "b"}}))
    with pytest.raises(mod.AuthorizationFailed, match="Desktop"):
        mod.load_client_secrets(web)
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"installed": {"client_id": "a", "client_secret": "b"}}))
    assert mod.load_client_secrets(ok) == ("a", "b")


def test_refuses_tty_before_starting_flow(mod: ModuleType, tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"installed": {"client_id": "a", "client_secret": "b"}}))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def no_flow(**_: Any) -> None:
        raise AssertionError("flow must not start")

    monkeypatch.setattr(mod, "run_loopback_flow", no_flow)
    assert mod.main(["--client-secrets", str(ok)]) == 3
