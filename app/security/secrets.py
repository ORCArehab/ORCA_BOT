"""Secret providers (``app.domain.ports.SecretProvider``).

* :class:`SecretManagerProvider` — Google Secret Manager via the async client with
  Application Default Credentials (Cloud Run service identity). Values are cached in memory
  for a short TTL (default 60 s) so that rotation takes effect quickly; values are never
  logged, never included in exception messages and never cached on disk.
* :class:`LocalSecretProvider` — in-memory provider for ``environment in {local, test}`` ONLY.
  Reads ``ORCA_LOCAL_SECRET__<NAME>`` environment variables. Constructing it in staging or
  production raises :class:`~app.core.exceptions.ConfigurationError`.

Secret *names* may be full resource names
(``projects/P/secrets/S/versions/latest``), secret resource names (``projects/P/secrets/S``)
or bare secret ids (``S``; resolved against ``settings.gcp_project_id``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol, cast

from app.core.config import Settings
from app.core.exceptions import ConfigurationError, ExternalServiceError, NotFoundError
from app.domain.enums import Environment

logger = logging.getLogger(__name__)

LOCAL_ENVIRONMENTS: Final[frozenset[Environment]] = frozenset(
    {Environment.LOCAL, Environment.TEST}
)
LOCAL_SECRET_ENV_PREFIX: Final = "ORCA_LOCAL_SECRET__"  # noqa: S105 - env var prefix

_RESOURCE_RE: Final = re.compile(
    r"^projects/(?P<project>[^/]+)/secrets/(?P<secret>[^/]+)(?:/versions/(?P<version>[^/]+))?$"
)
_SECRET_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,255}$")


@dataclass(frozen=True, slots=True)
class SecretName:
    project: str
    secret_id: str
    version: str = "latest"

    @property
    def secret_resource(self) -> str:
        return f"projects/{self.project}/secrets/{self.secret_id}"

    @property
    def version_resource(self) -> str:
        return f"{self.secret_resource}/versions/{self.version}"


def parse_secret_name(name: str, default_project: str) -> SecretName:
    """Parse a secret reference. Raises ConfigurationError for malformed names."""
    candidate = (name or "").strip()
    match = _RESOURCE_RE.match(candidate)
    if match:
        return SecretName(
            project=match.group("project"),
            secret_id=match.group("secret"),
            version=match.group("version") or "latest",
        )
    if _SECRET_ID_RE.match(candidate):
        return SecretName(project=default_project, secret_id=candidate)
    raise ConfigurationError("Malformed secret reference")


def local_env_var_for(name: str) -> str:
    """Environment variable consulted by :class:`LocalSecretProvider` for ``name``.

    ``projects/P/secrets/orca-ai-calendar-channel-token/versions/latest`` →
    ``ORCA_LOCAL_SECRET__ORCA_AI_CALENDAR_CHANNEL_TOKEN``.
    """
    match = _RESOURCE_RE.match((name or "").strip())
    secret_id = match.group("secret") if match else (name or "")
    return LOCAL_SECRET_ENV_PREFIX + re.sub(r"[^A-Za-z0-9]+", "_", secret_id).strip("_").upper()


# ---------------------------------------------------------------------------------------------
# Local / test provider
# ---------------------------------------------------------------------------------------------


class LocalSecretProvider:
    """In-memory secrets for local development and tests. Never usable in staging/prod."""

    def __init__(
        self,
        settings: Settings,
        *,
        initial: Mapping[str, str] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        if settings.environment not in LOCAL_ENVIRONMENTS:
            raise ConfigurationError(
                "LocalSecretProvider is only permitted when ORCA_ENVIRONMENT is local or test"
            )
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._values: dict[str, str] = {}
        for key, value in (initial or {}).items():
            self._values[local_env_var_for(key)] = value

    async def get_secret(self, name: str) -> str:
        key = local_env_var_for(name)
        if key in self._values:
            return self._values[key]
        value = self._environ.get(key)
        if value is None:
            raise NotFoundError(f"Local secret not configured (set {key})")
        return value

    async def set_secret(self, name: str, value: str) -> None:
        self._values[local_env_var_for(name)] = value


# ---------------------------------------------------------------------------------------------
# Google Secret Manager provider
# ---------------------------------------------------------------------------------------------


class _SecretPayload(Protocol):
    data: bytes


class _AccessResponse(Protocol):
    payload: _SecretPayload


class SecretManagerClientLike(Protocol):
    """Subset of ``SecretManagerServiceAsyncClient`` used here (eases testing)."""

    async def access_secret_version(self, *, name: str, **kwargs: Any) -> Any: ...
    async def add_secret_version(self, *, parent: str, payload: Any, **kwargs: Any) -> Any: ...


def _default_client_factory() -> SecretManagerClientLike:
    from google.cloud import secretmanager_v1

    client: Any = secretmanager_v1.SecretManagerServiceAsyncClient()
    return cast(SecretManagerClientLike, client)


class SecretManagerProvider:
    """Google Secret Manager with a short in-memory TTL cache. Uses ADC."""

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: Callable[[], SecretManagerClientLike] | None = None,
        ttl_seconds: float = 60.0,
        timeout_seconds: float = 10.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._project = settings.gcp_project_id
        self._client_factory = client_factory or _default_client_factory
        self._client: SecretManagerClientLike | None = None
        self._ttl = ttl_seconds
        self._timeout = timeout_seconds
        self._monotonic = monotonic
        self._cache: dict[str, tuple[float, str]] = {}
        self._lock = asyncio.Lock()

    def _get_client(self) -> SecretManagerClientLike:
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    async def get_secret(self, name: str) -> str:
        ref = parse_secret_name(name, self._project)
        key = ref.version_resource
        cached = self._cache.get(key)
        now = self._monotonic()
        if cached is not None and cached[0] > now:
            return cached[1]
        async with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[0] > self._monotonic():
                return cached[1]
            try:
                response = await self._get_client().access_secret_version(
                    name=key, timeout=self._timeout
                )
                value = bytes(response.payload.data).decode("utf-8")
            except Exception as exc:
                # Never include payloads; the resource name is not sensitive.
                logger.warning(
                    "secret access failed",
                    extra={"secret_resource": ref.secret_resource,
                           "error_type": type(exc).__name__},
                )
                raise _translate_error(exc) from None
            self._cache[key] = (self._monotonic() + self._ttl, value)
            return value

    async def set_secret(self, name: str, value: str) -> None:
        """Add a new secret version (e.g. rotated OAuth refresh token)."""
        ref = parse_secret_name(name, self._project)
        try:
            await self._get_client().add_secret_version(
                parent=ref.secret_resource,
                payload={"data": value.encode("utf-8")},
                timeout=self._timeout,
            )
        except Exception as exc:
            logger.warning(
                "secret version add failed",
                extra={"secret_resource": ref.secret_resource, "error_type": type(exc).__name__},
            )
            raise _translate_error(exc) from None
        finally:
            # Invalidate every cached version of this secret.
            for cached_key in [k for k in self._cache if k.startswith(ref.secret_resource + "/")]:
                self._cache.pop(cached_key, None)
        logger.info("secret version added", extra={"secret_resource": ref.secret_resource})

    def clear_cache(self) -> None:
        self._cache.clear()


def _translate_error(exc: Exception) -> Exception:
    name = type(exc).__name__
    if name == "NotFound":
        return NotFoundError("Secret not found")
    if name in {"PermissionDenied", "Forbidden", "Unauthenticated", "DefaultCredentialsError"}:
        return ConfigurationError("Secret Manager access denied for the service identity")
    return ExternalServiceError(f"Secret Manager error ({name})")
