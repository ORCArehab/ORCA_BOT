"""Locally generated Google-style OIDC signing keys (for real-verifier scenarios).

Generates an RSA key, publishes it on the simulated
``https://www.googleapis.com/oauth2/v1/certs`` (PEM X.509) and ``/oauth2/v3/certs`` (JWK)
endpoints, and mints RS256 ID tokens shaped like those Pub/Sub push / Cloud Tasks / Cloud
Scheduler send (iss=https://accounts.google.com, aud, email, email_verified, exp, iat, sub).
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from .workspace import GoogleWorkspaceSim


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class OidcSigner:
    def __init__(self, kid: str = "sim-key-1") -> None:
        self.kid = kid
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.now(UTC)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sim.googleapis.com")])
        self.cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(self.key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
            .sign(self.key, hashes.SHA256())
        )

    def install(self, sim: GoogleWorkspaceSim) -> None:
        pem = self.cert.public_bytes(serialization.Encoding.PEM).decode()
        sim.oidc_certs_v1[self.kid] = pem
        pub = self.key.public_key().public_numbers()
        sim.oidc_jwks.append({
            "kty": "RSA", "alg": "RS256", "use": "sig", "kid": self.kid,
            "n": _b64(pub.n.to_bytes((pub.n.bit_length() + 7) // 8, "big")),
            "e": _b64(pub.e.to_bytes((pub.e.bit_length() + 7) // 8, "big")),
        })

    def mint(self, *, audience: str, email: str, issued_at: datetime | None = None,
             lifetime: int = 3600, issuer: str = "https://accounts.google.com",
             email_verified: bool = True, extra: dict[str, Any] | None = None) -> str:
        iat = int((issued_at or datetime.now(UTC)).timestamp())
        claims: dict[str, Any] = {
            "iss": issuer, "aud": audience, "azp": "1234567890", "sub": "1234567890",
            "email": email, "email_verified": email_verified, "iat": iat, "exp": iat + lifetime,
        }
        if extra:
            claims.update(extra)
        header = {"alg": "RS256", "kid": self.kid, "typ": "JWT"}
        signing_input = (_b64(json.dumps(header, separators=(",", ":")).encode()) + "." +
                         _b64(json.dumps(claims, separators=(",", ":")).encode()))
        sig = self.key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return signing_input + "." + _b64(sig)
