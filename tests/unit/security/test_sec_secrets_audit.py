"""Secret providers, AuditService, MockDirectory and RBAC helpers."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.audit.service import AuditService, sanitize_details
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.exceptions import (
    AuthorizationError,
    ConfigurationError,
    ExternalServiceError,
    NotFoundError,
)
from app.domain.enums import AuditAction, Environment, OperatingMode, Role
from app.domain.models import AuditRecord, DirectoryUser, Principal
from app.permissions.directory import MockDirectory
from app.permissions.rbac import is_operator, parse_roles, require_roles
from app.security.secrets import (
    LocalSecretProvider,
    SecretManagerProvider,
    local_env_var_for,
    parse_secret_name,
)

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
SECRET = "projects/orca-test/secrets/orca-ai-bot-oauth/versions/latest"


def settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"environment": Environment.TEST, "mode": OperatingMode.MOCK,
                            "_env_file": None, "gcp_project_id": "orca-test"}
    base.update(kw)
    return Settings(**base)


# ---------------------------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------------------------


def test_parse_secret_name() -> None:
    ref = parse_secret_name(SECRET, "default")
    assert (ref.project, ref.secret_id, ref.version) == ("orca-test", "orca-ai-bot-oauth",
                                                         "latest")
    assert parse_secret_name("my-secret", "p1").version_resource == (
        "projects/p1/secrets/my-secret/versions/latest")
    for bad in ("", "projects/x", "../etc/passwd", "a b"):
        with pytest.raises(ConfigurationError):
            parse_secret_name(bad, "p")


def test_local_env_var_name() -> None:
    assert local_env_var_for(SECRET) == "ORCA_LOCAL_SECRET__ORCA_AI_BOT_OAUTH"


async def test_local_provider_env_and_memory() -> None:
    p = LocalSecretProvider(settings(), environ={"ORCA_LOCAL_SECRET__ORCA_AI_BOT_OAUTH": "v1"})
    assert await p.get_secret(SECRET) == "v1"
    await p.set_secret(SECRET, "v2")
    assert await p.get_secret(SECRET) == "v2"
    with pytest.raises(NotFoundError) as exc:
        await p.get_secret("missing-secret")
    assert "v1" not in str(exc.value)


@pytest.mark.parametrize("env", [Environment.STAGING])
def test_local_provider_refused(env: Environment) -> None:
    with pytest.raises(ConfigurationError):
        LocalSecretProvider(settings(environment=env, mode=OperatingMode.PREVIEW))


class FakeSMClient:
    def __init__(self) -> None:
        self.versions: dict[str, list[str]] = {}
        self.access_calls = 0
        self.fail: Exception | None = None

    async def access_secret_version(self, *, name: str, **kwargs: Any) -> Any:
        self.access_calls += 1
        if self.fail:
            raise self.fail
        secret = name.rsplit("/versions/", 1)[0]
        if secret not in self.versions:
            raise type("NotFound", (Exception,), {})("nope")
        return SimpleNamespace(payload=SimpleNamespace(data=self.versions[secret][-1].encode()))

    async def add_secret_version(self, *, parent: str, payload: Any, **kwargs: Any) -> Any:
        self.versions.setdefault(parent, []).append(payload["data"].decode())
        return SimpleNamespace(name=f"{parent}/versions/{len(self.versions[parent])}")


async def test_secret_manager_cache_and_rotation(caplog: pytest.LogCaptureFixture) -> None:
    client = FakeSMClient()
    client.versions["projects/orca-test/secrets/orca-ai-bot-oauth"] = ["refresh-v1-SYNTH"]
    t = [0.0]
    p = SecretManagerProvider(settings(), client_factory=lambda: client, ttl_seconds=60,
                              monotonic=lambda: t[0])
    caplog.set_level(logging.DEBUG)
    assert await p.get_secret(SECRET) == "refresh-v1-SYNTH"
    assert await p.get_secret(SECRET) == "refresh-v1-SYNTH"
    assert client.access_calls == 1  # cached
    t[0] = 61
    await p.get_secret(SECRET)
    assert client.access_calls == 2  # TTL expired
    await p.set_secret(SECRET, "refresh-v2-SYNTH")
    assert await p.get_secret(SECRET) == "refresh-v2-SYNTH"  # cache invalidated
    assert "refresh-v1-SYNTH" not in caplog.text
    assert "refresh-v2-SYNTH" not in caplog.text


async def test_secret_manager_error_translation() -> None:
    client = FakeSMClient()
    p = SecretManagerProvider(settings(), client_factory=lambda: client)
    with pytest.raises(NotFoundError):
        await p.get_secret(SECRET)
    client.fail = type("PermissionDenied", (Exception,), {})("denied for value SYNTH")
    with pytest.raises(ConfigurationError) as exc:
        await p.get_secret("other")
    assert "SYNTH" not in str(exc.value)
    client.fail = RuntimeError("x")
    with pytest.raises(ExternalServiceError):
        await p.get_secret("third")


# ---------------------------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------------------------


class FakeUow:
    def __init__(self, store: list[tuple[AuditRecord, str | None]], fail: bool) -> None:
        self.store = store
        self.fail = fail
        self.committed = False
        self.audit = self

    async def append(self, record: AuditRecord, *, request_id: str | None = None) -> None:
        if self.fail:
            raise RuntimeError("db down")
        self.store.append((record, request_id))

    async def __aenter__(self) -> FakeUow:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True


def test_sanitize_details_strips_content() -> None:
    out = sanitize_details({
        "transcript": "Patient detail", "summary": "x", "count": 3,
        "nested": {"html_body": "<p>", "reason": "token ya29.abcdefSYNTH"},
        "recipient": "alex.rivera@orcarehab.com",
    })
    assert "transcript" not in out
    assert "summary" not in out
    assert out["_removed_keys"] == ["nested.html_body", "summary", "transcript"]
    assert "ya29" not in out["nested"]["reason"]
    assert out["recipient"] == "alex.rivera@orcarehab.com"  # identity kept for accountability
    assert out["count"] == 3


async def test_audit_writes_redacted_record(caplog: pytest.LogCaptureFixture) -> None:
    store: list[tuple[AuditRecord, str | None]] = []
    svc = AuditService(lambda: FakeUow(store, fail=False),  # type: ignore[arg-type,return-value]
                       FrozenClock(NOW), request_id_getter=lambda: "req-1")
    caplog.set_level(logging.INFO, logger="orca.audit")
    iid = uuid.uuid4()
    await svc.record(AuditRecord(action=AuditAction.SUMMARY_VIEWED,
                                 actor="jordan.lee@orcarehab.com", meeting_instance_id=iid,
                                 details={"text": "PHI", "api_key": "k"}))
    rec, req = store[0]
    assert req == "req-1"
    assert rec.occurred_at == NOW
    assert "text" not in rec.details
    assert rec.details["api_key"] == "[REDACTED]"
    assert any(r.name == "orca.audit" for r in caplog.records)
    assert "PHI" not in caplog.text


async def test_audit_failure_does_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    svc = AuditService(lambda: FakeUow([], fail=True),  # type: ignore[arg-type,return-value]
                       FrozenClock(NOW))
    caplog.set_level(logging.ERROR)
    await svc.record(AuditRecord(action=AuditAction.ACCESS_DENIED, actor="system"))
    assert any(r.levelno == logging.ERROR and "audit write failed" in r.getMessage()
               for r in caplog.records)


async def test_audit_without_uow_logs_only() -> None:
    await AuditService(None, FrozenClock(NOW)).record(
        AuditRecord(action=AuditAction.CONFIG_VIOLATION, actor="system"))


async def test_audit_oversized_details_truncated() -> None:
    out = sanitize_details({f"k{i}": "x" * 500 for i in range(40)})
    assert out.get("_truncated") is True


# ---------------------------------------------------------------------------------------------
# Directory / RBAC
# ---------------------------------------------------------------------------------------------


async def test_mock_directory_programmable() -> None:
    d = MockDirectory(users=[])
    assert await d.get_user("x@orcarehab.com") is None
    d.add_user(DirectoryUser(email="X@OrcaRehab.com", roles=frozenset({Role.HR})))
    user = await d.get_user(" x@orcarehab.com ")
    assert user is not None
    assert user.email == "x@orcarehab.com"
    d.set_active("x@orcarehab.com", False)
    u2 = await d.get_user("x@orcarehab.com")
    assert u2 is not None
    assert not u2.active
    d.set_roles("x@orcarehab.com", [Role.IT])
    u3 = await d.get_user("x@orcarehab.com")
    assert u3 is not None
    assert u3.roles == frozenset({Role.IT})
    d.remove_user("x@orcarehab.com")
    assert await d.get_user("x@orcarehab.com") is None
    with pytest.raises(KeyError):
        d.set_active("ghost@orcarehab.com", True)


async def test_default_directory_synthetic_only() -> None:
    users = MockDirectory().all_users()
    assert users
    assert all(u.email.endswith("@orcarehab.com") for u in users)


def test_rbac_helpers() -> None:
    admin = Principal(email="a@orcarehab.com", roles=frozenset({Role.ADMIN}))
    emp = Principal(email="e@orcarehab.com", roles=frozenset({Role.EMPLOYEE}))
    assert is_operator(admin)
    assert not is_operator(emp)
    require_roles(admin, Role.ADMIN, Role.IT)
    with pytest.raises(AuthorizationError):
        require_roles(emp, Role.ADMIN)
    with pytest.raises(AuthorizationError):
        require_roles(admin)
    assert parse_roles("admin, IT") == frozenset({Role.ADMIN, Role.IT})
    with pytest.raises(ValueError, match="SUPER"):
        parse_roles("SUPER")
