"""Shared fixtures for Agent 6 security regression tests (synthetic data only)."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from google.auth.crypt import RSASigner, es256

from app.core.clock import FrozenClock
from app.core.config import Settings
from app.database.models import MeetingInstance
from app.domain.enums import (
    AttendeeResponse,
    Environment,
    MeetingPermission,
    OperatingMode,
    Sensitivity,
)
from app.domain.models import CalendarAttendee, CalendarEvent
from app.permissions.directory import MockDirectory
from app.permissions.policy import DefaultMeetingPolicy

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
BOT = "orcabot@orcarehab.com"
ORGANIZER = "alex.rivera@orcarehab.com"
ATTENDEE = "jordan.lee@orcarehab.com"
OTHER_EMPLOYEE = "sam.patel@orcarehab.com"
HR_USER = "casey.nguyen@orcarehab.com"
ADMIN_USER = "morgan.diaz@orcarehab.com"
IT_USER = "taylor.kim@orcarehab.com"
INACTIVE_USER = "riley.former@orcarehab.com"
EXTERNAL = "pat.vendor@example.com"


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "environment": Environment.TEST,
        "mode": OperatingMode.MOCK,
        "_env_file": None,
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(NOW)


@pytest.fixture
def directory() -> MockDirectory:
    return MockDirectory()


class Grants:
    """Programmable explicit-grant store (stands in for meeting_permissions)."""

    def __init__(self) -> None:
        self.data: dict[tuple[uuid.UUID, str], set[MeetingPermission]] = {}

    def grant(self, instance_id: uuid.UUID, email: str, *perms: MeetingPermission) -> None:
        self.data.setdefault((instance_id, email.lower()), set()).update(perms)

    async def lookup(self, instance_id: uuid.UUID, email: str) -> frozenset[MeetingPermission]:
        return frozenset(self.data.get((instance_id, email.lower()), set()))


@pytest.fixture
def grants() -> Grants:
    return Grants()


PolicyFactory = Callable[..., DefaultMeetingPolicy]


@pytest.fixture
def make_policy(directory: MockDirectory, grants: Grants) -> PolicyFactory:
    def _make(settings: Settings | None = None, **kwargs: Any) -> DefaultMeetingPolicy:
        return DefaultMeetingPolicy(
            settings or make_settings(), directory, grants_lookup=grants.lookup, **kwargs
        )

    return _make


def attendee(email: str, *, organizer: bool = False, is_self: bool = False,
             resource: bool = False,
             response: AttendeeResponse = AttendeeResponse.ACCEPTED) -> CalendarAttendee:
    return CalendarAttendee(email=email, organizer=organizer, is_self=is_self,
                            resource=resource, response_status=response)


def default_attendees(extra: Iterable[str] = ()) -> tuple[CalendarAttendee, ...]:
    return (
        attendee(ORGANIZER, organizer=True),
        attendee(BOT, is_self=True),
        attendee(ATTENDEE),
        *(attendee(e) for e in extra),
    )


def make_event(**overrides: Any) -> CalendarEvent:
    data: dict[str, Any] = {
        "event_id": "evt_synthetic_1",
        "ical_uid": "evt_synthetic_1@google.com",
        "status": "confirmed",
        "summary": "Weekly operations sync",
        "organizer_email": ORGANIZER,
        "start": NOW + timedelta(hours=1),
        "end": NOW + timedelta(hours=2),
        "attendees": default_attendees(),
        "meeting_code": "abc-mnop-xyz",
        "meet_uri": "https://meet.google.com/abc-mnop-xyz",
        "is_synthetic": True,
    }
    data.update(overrides)
    return CalendarEvent(**data)


def make_instance(*, sensitivity: Sensitivity = Sensitivity.STANDARD,
                  organizer: str = ORGANIZER, deleted: bool = False) -> MeetingInstance:
    return MeetingInstance(
        id=uuid.uuid4(),
        meeting_id=uuid.uuid4(),
        calendar_event_id=f"evt_{uuid.uuid4().hex}",
        title="Synthetic meeting",
        organizer_email=organizer,
        sensitivity=sensitivity,
        is_synthetic=True,
        deleted_at=NOW if deleted else None,
    )


# ---------------------------------------------------------------------------------------------
# JWT helpers (locally generated test keys only)
# ---------------------------------------------------------------------------------------------


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class RsaKey:
    def __init__(self, kid: str) -> None:
        self.kid = kid
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = self.private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        self.signer = RSASigner.from_string(pem, key_id=kid)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "orca-test-signer")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(self.private.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(NOW - timedelta(days=1))
            .not_valid_after(NOW + timedelta(days=30))
            .sign(self.private, hashes.SHA256())
        )
        self.cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode()

    def sign(self, claims: dict[str, Any], *, alg: str = "RS256", kid: str | None = None,
             header_extra: dict[str, Any] | None = None) -> str:
        header = {"alg": alg, "typ": "JWT", "kid": kid or self.kid, **(header_extra or {})}
        signing_input = (
            f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}"
        )
        sig = self.signer.sign(signing_input.encode())
        return f"{signing_input}.{b64url(sig)}"


class EcKey:
    def __init__(self, kid: str) -> None:
        self.kid = kid
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.signer = es256.ES256Signer(self.private, key_id=kid)
        nums = self.private.public_key().public_numbers()
        self.jwk = {
            "kty": "EC", "crv": "P-256", "alg": "ES256", "use": "sig", "kid": kid,
            "x": b64url(nums.x.to_bytes(32, "big")), "y": b64url(nums.y.to_bytes(32, "big")),
        }

    def sign(self, claims: dict[str, Any]) -> str:
        header = {"alg": "ES256", "typ": "JWT", "kid": self.kid}
        signing_input = (
            f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}"
        )
        return f"{signing_input}.{b64url(self.signer.sign(signing_input.encode()))}"


@pytest.fixture(scope="session")
def google_key() -> RsaKey:
    return RsaKey("google-test-kid-1")


@pytest.fixture(scope="session")
def rogue_key() -> RsaKey:
    return RsaKey("google-test-kid-1")  # same kid, different key => bad signature


@pytest.fixture(scope="session")
def chat_key() -> RsaKey:
    return RsaKey("chat-test-kid-1")


@pytest.fixture(scope="session")
def iap_key() -> EcKey:
    return EcKey("iap-test-kid-1")


def oidc_claims(**overrides: Any) -> dict[str, Any]:
    iat = int(NOW.timestamp()) - 60
    claims: dict[str, Any] = {
        "iss": "https://accounts.google.com",
        "aud": "https://orca-ai.example.run.app",
        "sub": "1234567890",
        "email": "pubsub-push@orca-ai-test.iam.gserviceaccount.com",
        "email_verified": True,
        "iat": iat,
        "exp": iat + 3600,
    }
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}
