"""Central backend configuration surface.

Design goals for contributors:
1. Keep config contract explicit and small.
2. Prefer nested keys for both TOML and env overrides.
3. Keep overrides ergonomic in real deployments (ignore unrelated env keys).
"""

from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    InitSettingsSource,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

BASE_DIR = Path(__file__).resolve().parent


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class AppSettings(_StrictModel):
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"],
    )
    site_url: str = "http://localhost:5173"
    log_level: str = "INFO"
    # Scope of the interactive API docs (/docs, /redoc, /openapi.json). Default
    # False exposes only the public /api/v1 endpoints, so the docs can be shared
    # without leaking the admin/rater surface or their model shapes. Set True in
    # local dev (never in prod) to document the full internal API too.
    expose_internal_docs: bool = False

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: object) -> list[str]:
        err = (
            "APP__CORS_ORIGINS must be a JSON array of strings, "
            "for example '[\"https://app.example.com\"]'."
        )
        if value is None:
            return ["*"]

        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(err) from exc

        if not isinstance(value, list):
            raise ValueError(err)

        if any(not isinstance(item, str) for item in value):
            raise ValueError(err)

        return [item.strip() for item in value if item.strip()]


class DatabaseSettings(_StrictModel):
    url: str = "postgresql://postgres:postgres@localhost:5432/human_rating_platform"


class ExportSettings(_StrictModel):
    stream_batch_size: int = Field(
        default=1000,
        ge=1,
    )
    # Byte ceiling for one documents.csv chunk in the API process. Independent
    # of uploads.max_insert_payload_bytes: that cap is for Postgres INSERT
    # statements, this one is for how much CSV we buffer before flushing to
    # the client. A page of 500KB parent documents in one StringIO is how the
    # old inline-text export would have OOM-killed the API.
    stream_chunk_max_bytes: int = Field(
        default=4 * 1024 * 1024,
        ge=1024,
    )


class UploadSettings(_StrictModel):
    # Upper bound on the text payload of a single question INSERT.
    #
    # SQLAlchemy batches inserts by row count, which is fine for short rows and
    # ruinous for long-context ones: a page of 500KB documents builds a
    # statement with hundreds of MB of parameters and OOM-kills a small
    # Postgres. Tune this down on a memory-constrained database, or up once the
    # instance has room, without needing a code change.
    max_insert_payload_bytes: int = Field(
        default=4 * 1024 * 1024,
        ge=1024,
    )


class TestingSettings(_StrictModel):
    export_seed_row_count: int = Field(
        default=1500,
        ge=1,
    )


class ClerkSettings(_StrictModel):
    issuer: str = ""
    jwks_url: str = ""
    audience: str = "human-rating-platform-admin-api"


class SeedingSettings(_StrictModel):
    enabled: bool = False
    experiment_name: str = "Seed - Local Baseline"
    question_count: int = Field(default=50, ge=1)
    num_ratings_per_question: int = Field(default=3, ge=1)
    prolific_completion_url: str | None = None


class ProlificSettings(_StrictModel):
    api_token: str = ""
    base_url: str = "https://api.prolific.com/api/v1"
    project_id: str = ""
    # Prefix applied to any Prolific-visible names we create (e.g. participant
    # groups) so dev and prod stay distinguishable when they share a project.
    env_label: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.api_token.strip())


class GcsAccessSettings(_StrictModel):
    """How a reader reaches a private gs:// bucket (services/gcs.py).

    Keyless access through Workload Identity Federation: the host (Render's
    managed OIDC) writes a short-lived identity token to a file, and the
    platform exchanges it for Google credentials. Set the provider's audience
    ("//iam.googleapis.com/projects/<n>/locations/global/
    workloadIdentityPools/<pool>/providers/<provider>") to turn this on; the
    token file defaults to Render's AWS_WEB_IDENTITY_TOKEN_FILE. The service
    account, when given, is impersonated so the bucket grant stays on it.
    Unset, Application Default Credentials are used instead.
    """

    gcs_wif_audience: str = ""
    gcs_wif_token_file: str = ""
    gcs_impersonate_service_account: str = ""


class TermsSettings(GcsAccessSettings):
    # Where rater consent and debrief statements live: `gs://bucket/prefix`
    # (a private bucket, read with the credentials above), an `https://`
    # prefix, or a `file://` path relative to the backend directory. Read
    # live when an admin configures or publishes an experiment; whatever an
    # experiment pins is archived in the database. The platform deliberately
    # ships no statement text of its own: unset, the consent screen shows a
    # placeholder saying so. Layout: services/terms/source.py.
    source_url: str = ""


class SlackSettings(_StrictModel):
    # Incoming webhook for admin alerts
    webhook_url: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.webhook_url.strip())


class MediaSettings(GcsAccessSettings):
    # Where the images that question `content` blocks reference live:
    # `gs://bucket/prefix` (a private bucket, read with the credentials
    # above) or `file://folder` (local dev and tests; relative to the
    # backend directory). Each object is named by the SHA-256 hex digest of
    # its bytes, the layout of the inference pipeline's media store, so that
    # store syncs to the bucket as is. Unset means uploads carrying image
    # blocks are refused. Layout: services/media/source.py.
    source_url: str = ""
    # Largest image an upload admits, in bytes. The assistance models get each
    # image inline, and the strictest provider limit in use (Claude: 10 MB of
    # base64, about 7.5 MB raw) would otherwise fail at assistance time, where
    # it is hard to see. Checked at upload from the source's object sizes.
    max_image_bytes: int = 7_000_000

    @field_validator("source_url")
    @classmethod
    def _source_url_scheme(cls, value: str) -> str:
        value = value.strip()
        if value and not value.startswith(("gs://", "file://")):
            raise ValueError(
                f"MEDIA__SOURCE_URL must be gs://bucket/prefix or file://folder, got {value!r}"
            )
        if value.startswith("gs://") and not value[len("gs://") :].split("/", 1)[0]:
            raise ValueError("MEDIA__SOURCE_URL gs:// needs a bucket name")
        return value


class LLMModels:
    CLAUDE_SONNET = "openrouter/anthropic/claude-sonnet-4-6"
    CLAUDE_HAIKU = "openrouter/anthropic/claude-haiku-4-5"
    GPT_4O = "openrouter/openai/gpt-4o"
    GPT_4O_MINI = "openrouter/openai/gpt-4o-mini"
    GEMINI_3_FLASH_PREVIEW = "openrouter/google/gemini-3-flash-preview"
    GEMINI_FLASH = "openrouter/google/gemini-2.0-flash"
    GEMINI_FLASH_LITE = "openrouter/google/gemini-2.5-flash-lite"
    LLAMA_70B = "openrouter/meta-llama/llama-3.3-70b-instruct"


class LLMSettings(_StrictModel):
    default_model: str = LLMModels.CLAUDE_SONNET
    decomposition_model: str = LLMModels.GEMINI_3_FLASH_PREVIEW
    confidence_model: str = LLMModels.GEMINI_FLASH_LITE
    clustering_model: str = LLMModels.GEMINI_FLASH_LITE
    openrouter_api_key: str = ""
    oai_api_key: str = ""
    max_tokens: int = 4096
    request_timeout: int = 60
    # Seconds for a call with tools: it runs its searches or code before it
    # answers and sends nothing until then. The inference pipeline's
    # answerer allowed 120. Such a call is not retried, so this must stay
    # under a preparation's EXECUTION_SECONDS (services/assistance/runner.py).
    tool_request_timeout: int = 120
    max_retries: int = 2


PilotCheckSeverity = Literal["error", "warning", "info"]


class PilotCheckSettings(_StrictModel):
    """The pilot check (docs/pilot-check.md). A hash of these values is stored
    on every run, so changing one marks earlier runs stale; `gate_mode`,
    `auto_start`, `runner` and `worker_concurrency` are left out, they change
    what a launch asks and when and where a run happens, not what it looked
    at."""

    # Served questions drawn per run (parent rows are header-only and skipped).
    sample_size: int = Field(default=15, ge=1, le=50)
    # <provider>/<model-id>, the same spelling as assistance_models entries.
    judge_model: str = "openrouter/anthropic/claude-sonnet-4-6"
    # "warn": creating a study asks the admin to confirm when the latest run is
    #         missing, stale, running, or has a warning or error. The check
    #         never refuses a launch: a judge will always find something.
    # "off":  creating a study ignores the check (the UI still shows it).
    gate_mode: Literal["warn", "off"] = "warn"
    # Start a run on its own when an upload or an edit leaves the experiment
    # ready to launch, so the result is there by the time an admin reaches the
    # launch step. Skipped while a run is in progress or the latest run
    # already covers the experiment as it is.
    auto_start: bool = True
    # "inline": the API process runs each check as a background task.
    # "worker": the API only queues it; the worker process
    #           (`python -m pilot_check_worker`) claims and runs it, so a run's
    #           LLM calls and memory stay off the process serving raters.
    runner: Literal["inline", "worker"] = "inline"
    # Runs one worker process takes on at once; the rest wait in the queue.
    worker_concurrency: int = Field(default=1, ge=1, le=8)
    # Per-check severity overrides, keyed by check name; each check has a
    # default in code (services/pilot_check/checks).
    severities: dict[str, PilotCheckSeverity] = Field(default_factory=dict)

    def sha256(self) -> str:
        material = self.model_dump_json(
            exclude={"gate_mode", "auto_start", "runner", "worker_concurrency"}
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


class FeedbackSummarySettings(_StrictModel):
    model: str = "oai/gpt-6-luna"
    reasoning_effort: Literal["low", "medium", "high"] = "medium"
    max_output_tokens: int = Field(default=128_000, ge=1)
    min_responses: int = Field(default=5, ge=1, le=1000)


class PrefetchSettings(_StrictModel):
    enable_all: bool = False
    worker_count: int = Field(default=8, ge=2, le=64)
    # Empty by default. Existing queue sessions remain drainable after removal.
    experiment_ids: list[int] = Field(default_factory=list)
    # Number ahead of the active question. Zero enables queue-only comparison.
    lookahead_questions: int = Field(default=1, ge=0, le=5)

    def enabled_for(self, experiment_id: int) -> bool:
        """Enroll globally or by allowlist; lookahead separately controls speculation."""
        return self.enable_all or experiment_id in self.experiment_ids


class Settings(BaseSettings):
    app: AppSettings = Field(default_factory=AppSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    exports: ExportSettings = Field(default_factory=ExportSettings)
    uploads: UploadSettings = Field(default_factory=UploadSettings)
    testing: TestingSettings = Field(default_factory=TestingSettings)
    clerk: ClerkSettings = Field(default_factory=ClerkSettings)
    seeding: SeedingSettings = Field(default_factory=SeedingSettings)
    prolific: ProlificSettings = Field(default_factory=ProlificSettings)
    terms: TermsSettings = Field(default_factory=TermsSettings)
    slack: SlackSettings = Field(default_factory=SlackSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    media: MediaSettings = Field(default_factory=MediaSettings)
    prefetch: PrefetchSettings = Field(default_factory=PrefetchSettings)
    pilot_check: PilotCheckSettings = Field(default_factory=PilotCheckSettings)
    feedback_summary: FeedbackSummarySettings = Field(default_factory=FeedbackSummarySettings)

    # Admin/session config (mapped from flat env vars for ergonomics)
    admin_auth_enabled: bool = Field(default=True)
    admin_allowlist: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Comma-separated list of allowlisted admin emails.",
    )
    # Google Groups whose people (nested groups included) are admitted like
    # admin_allowlist. Read as the platform's service account; see
    # services/admin_groups.py. Empty => the allowlist is the only gate.
    admin_groups: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Comma-separated list of Google Group emails whose members are admins.",
    )
    # Bearer keys for the programmatic /api/v1 read API (CLI / inference
    # pipelines). Comma-separated or JSON array so keys can be rotated by
    # adding a new one before retiring the old. Empty => the v1 API is
    # disabled (every request 401s).
    api_keys: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Comma-separated list of bearer keys for the /api/v1 programmatic API.",
    )
    app_secret_key: str = Field(
        description="Secret for signing the HTTP-only admin session cookie.",
    )
    # Dedicated secret for rater session tokens. If not provided, falls back to app_secret_key
    rater_session_secret_key: str | None = Field(
        default=None,
        description="Secret for signing rater session tokens (fallbacks to app_secret_key if unset).",
    )
    hrp_session_cookie: str = Field(default="hrp_session")
    hrp_session_max_age: int = Field(default=60 * 60 * 24 * 7)  # 7 days
    cookie_secure: bool = Field(default=False)

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / os.environ.get("ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        toml_file=BASE_DIR / "config.toml",
        env_nested_delimiter="__",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: InitSettingsSource,
        env_settings: EnvSettingsSource,
        dotenv_settings: DotEnvSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Highest priority first:
        # constructor kwargs > process env > .env > config.toml > file secrets.
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls),
            file_secret_settings,
        )

    @field_validator("admin_allowlist", "admin_groups", mode="before")
    @classmethod
    def parse_admin_allowlist(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            # Allow JSON array or comma-separated string
            value = value.strip()
            if value.startswith("["):
                try:
                    arr = json.loads(value)
                    if isinstance(arr, list):
                        return [str(x).strip() for x in arr if str(x).strip()]
                except json.JSONDecodeError:
                    pass
            return [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, list):
            return [str(x).strip() for x in value if str(x).strip()]
        return []

    @field_validator("api_keys", mode="before")
    @classmethod
    def parse_api_keys(cls, value: object) -> list[str]:
        # Same shape as admin_allowlist (JSON array or comma-separated), but
        # values are opaque secrets so case is preserved.
        if value is None:
            return []
        if isinstance(value, str):
            value = value.strip()
            if value.startswith("["):
                try:
                    arr = json.loads(value)
                    if isinstance(arr, list):
                        return [str(x).strip() for x in arr if str(x).strip()]
                except json.JSONDecodeError:
                    pass
            return [item.strip() for item in value.split(",") if item.strip()]
        if isinstance(value, list):
            return [str(x).strip() for x in value if str(x).strip()]
        return []

    @property
    def sync_database_url(self) -> str:
        url = self.database.url.strip()
        if url.startswith("postgresql+asyncpg://"):
            return f"postgresql://{url.removeprefix('postgresql+asyncpg://')}"
        if url.startswith("postgresql://"):
            return url
        raise RuntimeError("DATABASE__URL must start with postgresql:// or postgresql+asyncpg://")

    @property
    def async_database_url(self) -> str:
        return self.sync_database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    @property
    def effective_rater_session_secret(self) -> str:
        # Prefer dedicated secret; fallback to app_secret_key for backward compatibility
        return (self.rater_session_secret_key or self.app_secret_key).strip()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
