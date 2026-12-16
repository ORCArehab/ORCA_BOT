"""Typed application configuration (SHARED CONTRACT — owned by lead orchestrator).

All configuration is read from environment variables prefixed ``ORCA_`` (see .env.example).
Secrets are never given as values here: settings hold *Secret Manager resource names* or,
in MOCK/local mode only, inline placeholder values.

Safety defaults: MOCK mode, delivery disabled, no external AI, synthetic data only.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.domain.enums import AIProviderName, Environment, OperatingMode, TranscriptPersistence


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return value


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
        mode="before",
    )
    @classmethod
    def _csv(cls, v: object) -> object:
        return _split_csv(v)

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
        return self

    @property
    def all_internal_domains(self) -> set[str]:
        return {self.org_domain.lower(), *(d.lower() for d in self.internal_domains)}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
