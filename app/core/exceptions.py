"""Exception hierarchy (SHARED CONTRACT — lead). Agent 1 owns the HTTP exception handlers.

Rule: integration adapters translate provider errors into these types. Job runners use
``retryable`` to decide between retry-with-backoff and permanent failure.
Messages must never contain transcript text, tokens, or other sensitive payloads.
"""

from __future__ import annotations


class OrcaError(Exception):
    """Base class. ``code`` is a stable machine-readable identifier."""

    code: str = "ORCA_ERROR"
    http_status: int = 500
    retryable: bool = False

    def __init__(self, message: str = "", *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message or self.code)
        self.message = message or self.code
        self.retry_after_seconds = retry_after_seconds


# --- configuration / mode ---------------------------------------------------------------------
class ConfigurationError(OrcaError):
    code = "CONFIGURATION_ERROR"


class ModeViolation(OrcaError):
    """An action was attempted that the current operating mode forbids."""

    code = "MODE_VIOLATION"
    http_status = 409


# --- auth / policy ----------------------------------------------------------------------------
class AuthenticationError(OrcaError):
    code = "UNAUTHENTICATED"
    http_status = 401


class AuthorizationError(OrcaError):
    code = "FORBIDDEN"
    http_status = 403


class WebhookVerificationError(AuthenticationError):
    code = "WEBHOOK_VERIFICATION_FAILED"


class PolicyDenied(AuthorizationError):
    code = "POLICY_DENIED"


# --- domain -----------------------------------------------------------------------------------
class NotFoundError(OrcaError):
    code = "NOT_FOUND"
    http_status = 404


class InvalidStateTransition(OrcaError):
    code = "INVALID_STATE_TRANSITION"
    http_status = 409


class ConcurrencyConflict(OrcaError):
    """Optimistic-lock or lease conflict: another worker owns this work. Safe to drop/retry."""

    code = "CONCURRENCY_CONFLICT"
    http_status = 409
    retryable = True


# --- external services ------------------------------------------------------------------------
class ExternalServiceError(OrcaError):
    code = "EXTERNAL_SERVICE_ERROR"
    http_status = 502
    retryable = True


class RateLimited(ExternalServiceError):
    code = "RATE_LIMITED"


class CredentialsExpired(ExternalServiceError):
    """OAuth refresh token revoked/expired. Not retryable until an operator re-authorizes."""

    code = "CREDENTIALS_EXPIRED"
    retryable = False


class GoogleAPIError(ExternalServiceError):
    code = "GOOGLE_API_ERROR"


class TranscriptNotReady(ExternalServiceError):
    code = "TRANSCRIPT_NOT_READY"
    retryable = True


class TranscriptUnavailable(OrcaError):
    """No transcript exists for this meeting (transcription not enabled)."""

    code = "TRANSCRIPT_UNAVAILABLE"


class TranscriptAccessDenied(OrcaError):
    code = "TRANSCRIPT_ACCESS_DENIED"
    http_status = 403


class AIProviderError(ExternalServiceError):
    code = "AI_PROVIDER_ERROR"


class AITimeout(AIProviderError):
    code = "AI_TIMEOUT"


class AIOutputValidationError(AIProviderError):
    """Model output failed schema validation after the allowed repair attempts."""

    code = "AI_OUTPUT_INVALID"
    retryable = False  # repair already attempted in-process; re-running costs tokens


class ProviderNotAllowed(ConfigurationError):
    code = "AI_PROVIDER_NOT_ALLOWED"


class DeliveryError(ExternalServiceError):
    code = "DELIVERY_ERROR"


class PermanentDeliveryError(DeliveryError):
    code = "DELIVERY_PERMANENT_ERROR"
    retryable = False


class TelephonyOutcomeUnknown(ExternalServiceError):
    """The call request timed out: the provider may or may not have placed the call.
    Never retried automatically (a second call would join the meeting twice)."""

    code = "TELEPHONY_OUTCOME_UNKNOWN"
    retryable = False


class PermanentExternalError(ExternalServiceError):
    """A 4xx-class provider error that retrying cannot fix (bad number, bad request)."""

    code = "EXTERNAL_PERMANENT_ERROR"
    retryable = False
