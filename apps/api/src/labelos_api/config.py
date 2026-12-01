import json
import os
import re
from functools import lru_cache
from typing import Literal
from uuid import UUID

from labelos_database.config import DatabaseSettings
from pydantic import Field, SecretStr, field_validator


class Settings(DatabaseSettings):
    app_name: str = "Label OS API"
    app_version: str = "0.0.0"
    environment: str = "local"
    api_host: str = "0.0.0.0"
    api_port: int = 4000
    log_level: str = "INFO"
    log_format: str = "json"
    service_name: str = "labelos-api"
    api_v1_prefix: str = "/api/v1"
    allowed_frontend_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000"],
    )
    auth_provider: str = "workos"
    workos_client_id: str | None = None
    workos_api_key: str | None = Field(default=None, repr=False)
    workos_issuer_url: str = "https://api.workos.com"
    workos_jwks_url: str | None = None
    workos_audience: str | None = None
    workos_webhook_secret: str | None = None
    credential_store_backend: str = "memory"
    credential_store_gcp_project_id: str | None = None
    credential_store_secret_prefix: str = "labelos-credential"
    youtube_oauth_client_id: str | None = None
    youtube_oauth_client_secret: str | None = None
    youtube_research_credentials: dict[UUID, str] = Field(
        default_factory=dict, repr=False
    )
    youtube_research_local_credential_ref: str | None = Field(default=None, repr=False)
    # Keep the existing adapter's fixed official origin; never accept a proxy URL.
    musicbrainz_base_url: str = "https://musicbrainz.org/ws/2"
    musicbrainz_user_agent: str | None = None
    musicbrainz_approval_ref: str | None = None
    lastfm_api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    delivery_receiver_backend: str = "unavailable"
    scheduling_execution_enabled: bool = False
    scheduling_authoring_enabled: bool = True
    scheduling_worker_auth_mode: Literal["google-oidc", "local-cli"] = "google-oidc"
    scheduling_worker_service_account_email: str | None = None
    scheduling_worker_service_account_subject: str | None = None
    scheduling_worker_oidc_audience: str | None = None
    scheduling_worker_workspace_id: UUID | None = None
    scheduling_worker_batch_size: int = Field(default=25, ge=1, le=1000)
    scheduling_worker_lease_seconds: int = Field(default=120, ge=1, le=3600)
    scheduling_worker_lateness_seconds: int = Field(default=300, ge=0, le=86400)
    scheduling_worker_timeout_seconds: int = Field(default=30, ge=1, le=300)
    publishing_execution_enabled: bool = False
    publishing_worker_workspace_id: UUID | None = None
    publishing_worker_batch_size: int = Field(default=25, ge=1, le=1000)
    publishing_worker_lease_seconds: int = Field(default=120, ge=1, le=3600)
    publishing_worker_timeout_seconds: int = Field(default=300, ge=1, le=3600)
    analytics_fixtures_enabled: bool = False
    analytics_execution_enabled: bool = False
    analytics_worker_workspace_id: UUID | None = None
    analytics_worker_batch_size: int = Field(default=25, ge=1, le=100)
    analytics_worker_lease_seconds: int = Field(default=60, ge=5, le=300)
    analytics_worker_provider: Literal["fixture", "youtube"] = "fixture"
    analytics_youtube_enabled: bool = False
    analytics_youtube_policy_ref: str | None = Field(default=None, max_length=160)
    analytics_retention_enabled: bool = False
    analytics_worker_runtime: Literal["local-cli", "cloud-run-job"] = "local-cli"

    @field_validator("musicbrainz_base_url")
    @classmethod
    def validate_musicbrainz_base_url(cls, value: str) -> str:
        if value != "https://musicbrainz.org/ws/2":
            raise ValueError("MUSICBRAINZ_BASE_URL must use the public Web Service v2")
        return value

    @field_validator("allowed_frontend_origins", mode="before")
    @classmethod
    def parse_origins(cls, value: str | list[str]) -> list[str]:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @property
    def is_development(self) -> bool:
        return self.environment.lower() in {"local", "development", "dev"}

    @property
    def is_test(self) -> bool:
        return self.environment.lower() == "test"

    @property
    def requires_strict_startup_validation(self) -> bool:
        return not self.is_development and not self.is_test

    @property
    def resolved_workos_jwks_url(self) -> str:
        if self.workos_jwks_url:
            return self.workos_jwks_url
        if not self.workos_client_id:
            raise ValueError("WORKOS_CLIENT_ID is required for WorkOS JWT validation")
        return f"https://api.workos.com/sso/jwks/{self.workos_client_id}"

    def validate_startup_environment(self) -> None:
        self.validate_delivery_receiver()
        self.validate_youtube_research_configuration()
        if not self.requires_strict_startup_validation:
            return

        if self.auth_provider.lower() == "workos":
            missing: list[str] = []
            if not self.workos_client_id:
                missing.append("WORKOS_CLIENT_ID")
            if not self.workos_issuer_url:
                missing.append("WORKOS_ISSUER_URL")
            if not self.workos_webhook_secret:
                missing.append("WORKOS_WEBHOOK_SECRET")

            if missing:
                joined = ", ".join(missing)
                raise RuntimeError(f"Missing required WorkOS API environment: {joined}")

            _ = self.resolved_workos_jwks_url

        self.validate_credential_store_backend()
        self.validate_youtube_oauth_configuration()

    def validate_delivery_receiver(self) -> None:
        if self.delivery_receiver_backend not in {"unavailable", "publishing"}:
            raise RuntimeError(
                "DELIVERY_RECEIVER_BACKEND must be unavailable or publishing; "
                "successful fake receivers are not deployable"
            )
        if self.delivery_receiver_backend == "publishing":
            if not self.database_url.startswith("postgresql+asyncpg://"):
                raise RuntimeError(
                    "Publishing delivery receiver requires PostgreSQL with asyncpg"
                )
            if self.database_echo:
                raise RuntimeError(
                    "Publishing delivery receiver DATABASE_ECHO must be false"
                )

    def validate_youtube_oauth_configuration(self) -> None:
        configured = bool(self.youtube_oauth_client_id) or bool(
            self.youtube_oauth_client_secret
        )
        complete = bool(self.youtube_oauth_client_id) and bool(
            self.youtube_oauth_client_secret
        )
        if configured and not complete:
            raise RuntimeError(
                "YOUTUBE_OAUTH_CLIENT_ID and YOUTUBE_OAUTH_CLIENT_SECRET must be "
                "configured together for YouTube direct OAuth"
            )

    def validate_youtube_research_configuration(self) -> None:
        refs = list(self.youtube_research_credentials.values())
        if self.youtube_research_local_credential_ref:
            if not self.is_development and not self.is_test:
                raise RuntimeError(
                    "The shared YouTube research reference is local-only"
                )
            refs.append(self.youtube_research_local_credential_ref)
        if not refs:
            return
        project = self.resolved_credential_store_gcp_project_id
        if self.credential_store_backend != "gcp-secret-manager" or not project:
            raise RuntimeError(
                "YouTube research requires a configured GCP credential store"
            )
        pattern = (
            rf"gcp-secret-manager://projects/{re.escape(project)}/secrets/"
            r"[A-Za-z0-9_-]{1,255}"
        )
        if any(not re.fullmatch(pattern, ref) for ref in refs):
            raise RuntimeError(
                "YouTube research references must use the configured project"
            )

    def validate_credential_store_backend(self) -> None:
        if not self.requires_strict_startup_validation:
            return

        if self.credential_store_backend.lower() == "memory":
            raise RuntimeError(
                "CREDENTIAL_STORE_BACKEND=memory is only allowed for local and test "
                "environments"
            )

        if self.credential_store_backend.lower() != "gcp-secret-manager":
            raise RuntimeError(
                "CREDENTIAL_STORE_BACKEND must be gcp-secret-manager in "
                "production-like environments"
            )

        if not self.resolved_credential_store_gcp_project_id:
            raise RuntimeError(
                "GCP_PROJECT_ID or GOOGLE_CLOUD_PROJECT is required for the "
                "GCP Secret Manager credential store"
            )

    @property
    def resolved_credential_store_gcp_project_id(self) -> str | None:
        return (
            self.credential_store_gcp_project_id
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or os.getenv("GCP_PROJECT_ID")
        )


@lru_cache
def get_settings() -> Settings:
    lastfm_api_key = os.getenv("LASTFM_API_KEY")
    scheduling_settings = {
        name: os.environ[name.upper()]
        for name in Settings.model_fields
        if name.startswith(("scheduling_", "publishing_", "analytics_"))
        and name.upper() in os.environ
    }
    return Settings(
        environment=os.getenv("APP_ENV", "local"),
        app_version=os.getenv("APP_VERSION", "0.0.0"),
        api_host=os.getenv("API_HOST", "0.0.0.0"),
        api_port=int(os.getenv("API_PORT", "4000")),
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        log_format=os.getenv("LOG_FORMAT", "json"),
        service_name=os.getenv("SERVICE_NAME", "labelos-api"),
        database_url=os.getenv("DATABASE_URL", DatabaseSettings().database_url),
        database_echo=os.getenv("DATABASE_ECHO", "false").lower()
        in {"1", "true", "yes", "on"},
        allowed_frontend_origins=os.getenv(
            "ALLOWED_FRONTEND_ORIGINS", "http://localhost:3000"
        ),
        auth_provider=os.getenv("AUTH_PROVIDER", "workos"),
        workos_client_id=os.getenv("WORKOS_CLIENT_ID") or None,
        workos_api_key=os.getenv("WORKOS_API_KEY") or None,
        workos_issuer_url=os.getenv("WORKOS_ISSUER_URL", "https://api.workos.com"),
        workos_jwks_url=os.getenv("WORKOS_JWKS_URL") or None,
        workos_audience=os.getenv("WORKOS_AUDIENCE") or None,
        workos_webhook_secret=os.getenv("WORKOS_WEBHOOK_SECRET") or None,
        credential_store_backend=os.getenv("CREDENTIAL_STORE_BACKEND", "memory"),
        credential_store_gcp_project_id=(
            os.getenv("CREDENTIAL_STORE_GCP_PROJECT_ID") or None
        ),
        credential_store_secret_prefix=os.getenv(
            "CREDENTIAL_STORE_SECRET_PREFIX",
            "labelos-credential",
        ),
        youtube_oauth_client_id=os.getenv("YOUTUBE_OAUTH_CLIENT_ID") or None,
        youtube_oauth_client_secret=os.getenv("YOUTUBE_OAUTH_CLIENT_SECRET") or None,
        youtube_research_credentials=json.loads(
            os.getenv("YOUTUBE_RESEARCH_CREDENTIALS", "{}")
        ),
        youtube_research_local_credential_ref=os.getenv(
            "YOUTUBE_RESEARCH_LOCAL_CREDENTIAL_REF"
        )
        or None,
        musicbrainz_base_url=os.getenv(
            "MUSICBRAINZ_BASE_URL", "https://musicbrainz.org/ws/2"
        ),
        musicbrainz_user_agent=os.getenv("MUSICBRAINZ_USER_AGENT") or None,
        musicbrainz_approval_ref=os.getenv("MUSICBRAINZ_APPROVAL_REF") or None,
        lastfm_api_key=SecretStr(lastfm_api_key) if lastfm_api_key else None,
        delivery_receiver_backend=os.getenv("DELIVERY_RECEIVER_BACKEND", "unavailable"),
        **scheduling_settings,
    )
