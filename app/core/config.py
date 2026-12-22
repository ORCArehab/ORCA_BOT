"""Typed application configuration (SHARED CONTRACT — owned by lead orchestrator).

All configuration is read from environment variables prefixed ``ORCA_`` (see .env.example).
Secrets are never given as values here: settings hold *Secret Manager resource names* or,
in MOCK/local mode only, inline placeholder values.

Safety defaults: MOCK mode, delivery disabled, no external AI, synthetic data only.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.domain.enums import (
    AIProviderName,
    Environment,
    OperatingMode,
    Sensitivity,
    TranscriptPersistence,
)


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return value


_PUBSUB_TOPIC_RE = r"projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/topics/[A-Za-z][\w.~+%-]{2,254}"

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ORCA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Runtime ---------------------------------------------------------------------------
    environment: Environment = Environment.LOCAL
    mode: OperatingMode = OperatingMode.MOCK
    # PRODUCTION mode additionally requires this explicit acknowledgement flag.
    production_enabled: bool = False
    log_level: str = "INFO"
    log_json: bool = True
    service_name: str = "orca-ai"
    # Public base URL of this Cloud Run service (used for webhook / task callback URLs).
    public_base_url: str = "http://localhost:8080"

    # --- Organization / bot identity ------------------------------------------------------
    org_domain: str = "orcarehab.com"
    bot_email: str = "orcabot@orcarehab.com"
    bot_display_name: str = "ORCA AI"
    # Extra domains treated as internal (e.g. aliases). External organizers are rejected.
    internal_domains: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # --- Pilot / policy -------------------------------------------------------------------
    # PILOT mode: only organizers in this allowlist are processed.
    pilot_organizer_allowlist: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # PILOT mode: deliveries restricted to these recipients (in addition to policy checks).
    pilot_recipient_allowlist: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Manual approval before distribution (forced on in PREVIEW and PILOT).
    require_manual_approval: bool = True
    # Recipient policy: ORGANIZER_ONLY (default) | ORGANIZER_AND_INTERNAL_ATTENDEES
    recipient_policy: str = "ORGANIZER_ONLY"
    # Meeting titles containing these keywords are classified as sensitive (e.g. HR).
    sensitive_title_keywords: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "hr", "human resources", "disciplinary", "termination", "performance review",
            "patient", "phi", "clinical", "legal", "investigation", "compensation", "payroll",
        ]
    )
    # Accept invitations automatically when policy allows (never in READ_ONLY/MOCK-external).
    auto_accept_invitations: bool = True

    # --- Database ---------------------------------------------------------------------------
    # postgresql+asyncpg://user@host:port/db  (Cloud SQL: unix socket via ?host=/cloudsql/...)
    database_url: SecretStr = SecretStr("postgresql+asyncpg://orca_dev@127.0.0.1:55432/orca_ai")
    database_schema: str = "orca_ai"
    db_pool_size: int = 5
    db_max_overflow: int = 2

    # --- Google -----------------------------------------------------------------------------
    gcp_project_id: str = "orca-ai-local"
    gcp_region: str = "us-central1"
    # Secret Manager resource holding the bot's OAuth client + refresh token JSON.
    google_oauth_secret_name: str = "projects/PROJECT/secrets/orca-ai-bot-oauth/versions/latest"
    google_oauth_client_id: str = ""
    # Calendar push channel verification token secret (Secret Manager resource name).
    calendar_channel_token_secret_name: str = (
        "projects/PROJECT/secrets/orca-ai-calendar-channel-token/versions/latest"
    )
    calendar_id: str = "primary"
    calendar_watch_ttl_seconds: int = 6 * 24 * 3600
    # Pub/Sub topic receiving Workspace Events (Meet) notifications.
    workspace_events_topic: str = "projects/PROJECT/topics/orca-ai-workspace-events"
    # Expected OIDC audience + service account for Pub/Sub push and Cloud Tasks callbacks.
    push_auth_audience: str = "http://localhost:8080"
    pubsub_push_service_account: str = ""
    tasks_invoker_service_account: str = ""
    scheduler_service_account: str = ""
    # Principal (human) authentication audiences: Google ID token client id and/or IAP audience
    # ("/projects/NUMBER/global/backendServices/ID" or "/projects/NUMBER/apps/PROJECT").
    principal_audience: str = ""
    iap_audience: str = ""
    # Google Chat app (separate identity from the bot user account).
    chat_app_service_account: str = ""
    chat_app_project_number: str = ""
    # Audience for Chat interaction bearer tokens when the app uses "HTTP endpoint URL" audience.
    chat_app_audience: str = ""
    # How Chat interaction requests are authenticated: project_number | endpoint_url | addon
    chat_app_auth_mode: str = "project_number"
    # Workspace add-on service agent email (only for chat_app_auth_mode=addon).
    chat_addon_service_account: str = ""
    # Authorized Chat spaces (resource names, e.g. spaces/AAAA...) allowed to receive summaries.
    chat_space_allowlist: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # --- Cloud Tasks ------------------------------------------------------------------------
    tasks_queue: str = "orca-ai-jobs"
    tasks_location: str = "us-central1"

    # --- Jobs -------------------------------------------------------------------------------
    job_max_attempts: int = 6
    job_lease_seconds: int = 300
    job_backoff_base_seconds: int = 30
    job_backoff_max_seconds: int = 3600
    # Transcript polling: how long after meeting end to keep waiting before NO_TRANSCRIPT.
    transcript_wait_max_hours: int = 24
    transcript_poll_interval_minutes: int = 15

    # --- AI ---------------------------------------------------------------------------------
    ai_provider: AIProviderName = AIProviderName.MOCK
    ai_model: str = "mock-deterministic-v1"
    # Explicit allowlist of approved providers for this environment. MOCK is always allowed.
    ai_provider_allowlist: Annotated[list[AIProviderName], NoDecode] = Field(
        default_factory=lambda: [AIProviderName.MOCK]
    )
    # Optional fallback provider — used ONLY if set AND in the allowlist.
    ai_fallback_provider: AIProviderName | None = None
    ai_fallback_model: str | None = None
    ai_timeout_seconds: float = 120.0
    ai_max_retries: int = 2
    ai_max_input_tokens: int = 100_000
    ai_chunk_tokens: int = 12_000
    ai_temperature: float = 0.1
    openai_api_key_secret_name: str = "projects/PROJECT/secrets/orca-ai-openai-key/versions/latest"
    anthropic_api_key_secret_name: str = (
        "projects/PROJECT/secrets/orca-ai-anthropic-key/versions/latest"
    )
    vertex_location: str = "us-central1"
    # Providers approved (BAA verified) for HR/CLINICAL-sensitivity meetings. Others are refused.
    ai_sensitive_provider_allowlist: Annotated[list[AIProviderName], NoDecode] = Field(
        default_factory=lambda: [AIProviderName.MOCK]
    )
    # Send temperature to providers (many current models reject it).
    ai_send_temperature: bool = False
    # Anthropic structured output: "output_config" (native JSON schema) | "tool" (forced tool)
    anthropic_structured_mode: str = "output_config"
    # Optional JSON price table {"model": {"input_per_1m": x, "output_per_1m": y}}; verify prices.
    ai_price_table_json: str = ""

    # --- Data retention ---------------------------------------------------------------------
    transcript_persistence: TranscriptPersistence = TranscriptPersistence.REFERENCE_ONLY
    # Evidence flag: PERSISTENT transcript storage requires documented privacy/compliance approval.
    transcript_persistence_approved: bool = False
    transcript_retention_days: int = 7
    summary_retention_days: int = 365
    audit_retention_days: int = 2190  # 6 years

    # --- Delivery ---------------------------------------------------------------------------
    # Master kill-switch: when False no external email/Chat message is ever sent.
    delivery_enabled: bool = False
    email_enabled: bool = True
    chat_enabled: bool = True
    dry_run: bool = False
    delivery_max_attempts: int = 5
    # Meeting timezone used for rendering when the calendar event has none.
    default_timezone: str = "America/Los_Angeles"

    # --- Phone dial-in transcription (docs/PHONE_DIALIN.md) --------------------------------
    # The bot dials the Meet phone number + PIN, announces itself, records the call (Twilio)
    # and transcribes it with Google Cloud Speech-to-Text. Off by default outside MOCK.
    phone_dialin_enabled: bool = False
    # Which carrier places the call: "ringcentral" (the phone agent, phone-agent/, using a
    # RingEX extension's SIP credentials) or "twilio" (Programmable Voice REST).
    phone_provider: Literal["ringcentral", "twilio"] = "ringcentral"
    # RingCentral: the app publishes dial orders to this Pub/Sub topic; the phone agent pulls
    # them (exactly-once subscription) and reports call events to /webhooks/ringcentral/events
    # with a Google OIDC token from its own service account (allowlisted below).
    ringcentral_command_topic: str = ""  # projects/<p>/topics/<t>
    ringcentral_agent_service_account: str = ""
    ringcentral_command_ttl_seconds: int = 300  # the agent drops older dial orders
    twilio_account_sid: str = ""  # not a secret (account identifier)
    # Secret Manager resource holding the Twilio auth token (or an API key secret).
    twilio_auth_token_secret_name: str = (
        "projects/PROJECT/secrets/orca-ai-twilio-auth-token/versions/latest"
    )
    twilio_from_number: str = ""  # E.164 caller id owned by the Twilio account
    twilio_api_base: str = "https://api.twilio.com"
    # Only dial numbers with these prefixes (toll-fraud guard). Meet US numbers are +1.
    phone_dialin_allowed_prefixes: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["+1"]
    )
    # Preferred dial-in region (conferenceData entryPoints regionCode).
    phone_dialin_region: str = "US"
    # Sensitivities the bot may record. HR/CLINICAL need verified BAAs (Twilio + Google).
    phone_dialin_sensitivities: Annotated[list[Sensitivity], NoDecode] = Field(
        default_factory=lambda: [Sensitivity.STANDARD, Sensitivity.CONFIDENTIAL]
    )
    # DTMF sent after the call connects ("w" = 0.5 s pause). {pin} is the meeting PIN.
    phone_send_digits_template: str = "wwwwwwww{pin}#"
    # RingCentral Video dial-in: {pin} is the meeting ID. The trailing "#" skips the optional
    # participant-ID prompt. When the invite has a numeric phone password,
    # ``phone_rcv_password_digits_template`` ({password}) is appended. Verify live.
    phone_rcv_send_digits_template: str = "wwwwwwww{pin}#wwwwww#"
    phone_rcv_password_digits_template: str = "wwwwww{password}#"
    phone_join_offset_seconds: int = 60  # dial this long after the scheduled start
    phone_announce_delay_seconds: int = 8  # silence before the announcement (PIN entry)
    phone_announcement: str = (
        "Hello, this is ORCA A.I., the ORCA Rehab meeting assistant. "
        "This meeting is being recorded and transcribed to prepare meeting notes for the "
        "organizer. If you do not consent, please ask the organizer to remove ORCA A.I. "
        "from the meeting."
    )
    phone_announcement_voice: str = "Polly.Joanna"
    # Hang up this long after the scheduled end (meetings that run over). Hard cap below.
    phone_max_overrun_minutes: int = 30
    phone_max_call_minutes: int = 240
    # Google Cloud Speech-to-Text v2 (batch, diarization) + a GCS bucket for audio/results.
    speech_project_id: str = ""  # defaults to gcp_project_id
    speech_location: str = "us"
    speech_model: str = "chirp_3"
    speech_language_codes: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["en-US"]
    )
    speech_diarization: bool = True
    speech_min_speakers: int = 1
    speech_max_speakers: int = 10
    transcription_bucket: str = ""  # bucket with a lifecycle rule (transcript retention)
    speech_poll_seconds: int = 60
    speech_max_wait_minutes: int = 240

    # --- Development guard ------------------------------------------------------------------
    # Outside PRODUCTION, refuse to process any meeting not explicitly marked synthetic/test,
    # unless this is set (requires PILOT with allowlist).
    allow_real_meeting_data: bool = False

    @field_validator(
        "internal_domains",
        "pilot_organizer_allowlist",
        "pilot_recipient_allowlist",
        "sensitive_title_keywords",
        "chat_space_allowlist",
        "ai_provider_allowlist",
        "ai_sensitive_provider_allowlist",
        "phone_dialin_allowed_prefixes",
        "phone_dialin_sensitivities",
        "speech_language_codes",
        mode="before",
    )
    @classmethod
    def _csv(cls, v: object) -> object:
        return _split_csv(v)

    @field_validator("ai_fallback_provider", "ai_fallback_model", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        # ``ORCA_AI_FALLBACK_PROVIDER=`` (as in .env.example) means "no fallback".
        return None if isinstance(v, str) and not v.strip() else v

    @model_validator(mode="after")
    def _enforce_mode_invariants(self) -> Settings:
        if self.mode == OperatingMode.PRODUCTION and not self.production_enabled:
            raise ValueError("PRODUCTION mode requires ORCA_PRODUCTION_ENABLED=true")
        if self.mode == OperatingMode.PRODUCTION and self.environment != Environment.PRODUCTION:
            raise ValueError("PRODUCTION mode is only allowed when ORCA_ENVIRONMENT=production")
        if self.mode == OperatingMode.MOCK and self.environment == Environment.PRODUCTION:
            raise ValueError("MOCK mode is not allowed in the production environment")
        if self.ai_provider != AIProviderName.MOCK and self.ai_provider not in (
            self.ai_provider_allowlist
        ):
            raise ValueError(f"AI provider {self.ai_provider} is not in ORCA_AI_PROVIDER_ALLOWLIST")
        if self.ai_fallback_provider is not None and self.ai_fallback_provider not in (
            self.ai_provider_allowlist
        ):
            raise ValueError("AI fallback provider must be explicitly allowlisted")
        if self.mode in (OperatingMode.PREVIEW, OperatingMode.PILOT):
            object.__setattr__(self, "require_manual_approval", True)
        if self.mode == OperatingMode.PILOT and not self.pilot_organizer_allowlist:
            raise ValueError("PILOT mode requires ORCA_PILOT_ORGANIZER_ALLOWLIST")
        if self.phone_dialin_enabled and self.mode != OperatingMode.MOCK:
            self._check_phone_settings()
        return self

    def _check_phone_settings(self) -> None:
        required: list[tuple[str, str]] = [("ORCA_TRANSCRIPTION_BUCKET", self.transcription_bucket)]
        if self.phone_provider == "twilio":
            required += [("ORCA_TWILIO_ACCOUNT_SID", self.twilio_account_sid),
                         ("ORCA_TWILIO_FROM_NUMBER", self.twilio_from_number)]
        else:
            required += [("ORCA_RINGCENTRAL_COMMAND_TOPIC", self.ringcentral_command_topic),
                         ("ORCA_RINGCENTRAL_AGENT_SERVICE_ACCOUNT",
                          self.ringcentral_agent_service_account)]
        missing = [name for name, value in required if not value]
        if self.phone_provider == "twilio" and "PROJECT" in self.twilio_auth_token_secret_name:
            missing.append("ORCA_TWILIO_AUTH_TOKEN_SECRET_NAME")
        if missing:
            raise ValueError(f"phone dial-in enabled but not configured: {', '.join(missing)}")
        if "{pin}" not in self.phone_send_digits_template:
            raise ValueError("ORCA_PHONE_SEND_DIGITS_TEMPLATE must contain {pin}")
        if "{pin}" not in self.phone_rcv_send_digits_template:
            raise ValueError("ORCA_PHONE_RCV_SEND_DIGITS_TEMPLATE must contain {pin}")
        if "{password}" not in self.phone_rcv_password_digits_template:
            raise ValueError("ORCA_PHONE_RCV_PASSWORD_DIGITS_TEMPLATE must contain {password}")
        if self.phone_provider == "twilio" and not self.twilio_api_base.startswith("https://"):
            raise ValueError("ORCA_TWILIO_API_BASE must be https")
        if self.phone_provider == "ringcentral":
            if not re.fullmatch(_PUBSUB_TOPIC_RE, self.ringcentral_command_topic):
                raise ValueError("ORCA_RINGCENTRAL_COMMAND_TOPIC must be projects/<p>/topics/<t>")
            if not 60 <= self.ringcentral_command_ttl_seconds <= 900:
                raise ValueError("ORCA_RINGCENTRAL_COMMAND_TTL_SECONDS must be 60..900")
        if not self.phone_dialin_allowed_prefixes:
            raise ValueError("ORCA_PHONE_DIALIN_ALLOWED_PREFIXES must not be empty")

    @property
    def effective_speech_project(self) -> str:
        return self.speech_project_id or self.gcp_project_id

    @property
    def all_internal_domains(self) -> set[str]:
        return {self.org_domain.lower(), *(d.lower() for d in self.internal_domains)}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
