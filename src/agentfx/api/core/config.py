import os
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from agentfx.core.deflated_sharpe import DEFAULT_DSR_THRESHOLD


def get_env_file() -> str:
    """
    Determine which environment file to load based on:
    1. ENVIRONMENT environment variable
    2. ENV_FILE environment variable (fallback for tests)
    3. Default to .env.development
    """
    environment = os.getenv("ENVIRONMENT", "").lower()

    env_mapping = {
        "development": ".env.development",
        "dev": ".env.development",
        "test": ".env.test",
        "testing": ".env.test",
        "uat": ".env.uat",
        "staging": ".env.staging",
        "stage": ".env.staging",
        "production": ".env.production",
        "prod": ".env.production",
    }

    if environment in env_mapping:
        return env_mapping[environment]

    # Fallback to ENV_FILE for backward compatibility
    env_file = os.getenv("ENV_FILE")
    if env_file:
        return env_file

    # Default to development environment
    return ".env.development"


class Settings(BaseSettings):
    # Project
    PROJECT_NAME: str = Field(
        default="AgentFX API",
        description="Name of the project for documentation and logging",
    )

    TESTING: bool = Field(
        default=False,
        env="TESTING",
        description="Whether the application is running in test mode",
    )

    API_V1_STR: str = Field(
        default="/api/v1", description="API version prefix for all endpoints"
    )

    AFX_DSR_THRESHOLD: float = Field(
        default=DEFAULT_DSR_THRESHOLD,
        gt=0.0,
        lt=1.0,
        description="Minimum full-OOS Deflated Sharpe probability for Gate B",
    )

    EVOLUTION_WORKER_GRACE_SECONDS: int = Field(
        default=7200,
        gt=0,
        description="Evolution worker startup limit and extra wall time for generation and validation shutdown",
    )

    ENVIRONMENT: Literal["development", "staging", "production", "test", "uat"] = Field(
        default="development",
        env="ENVIRONMENT",
        description="Current environment (development/staging/production/test/uat)",
    )

    DEBUG: bool = Field(
        default=False,
        env="DEBUG",
        description="Enable debug mode (more verbose logging)",
    )

    # Security
    SECRET_KEY: str = Field(
        default="your-secret-key-here",
        env="SECRET_KEY",
        description="Secret key for JWT token generation (MUST be changed in production)",
    )

    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(
        default=60,  # 1 hour - use refresh tokens for longer sessions
        env="ACCESS_TOKEN_EXPIRE_MINUTES",
        description="JWT token expiration time in minutes",
    )

    EVIDENCE_KEY_PE: SecretStr = Field(default=SecretStr(""), env="EVIDENCE_KEY_PE")
    EVIDENCE_KEY_DEVIN: SecretStr = Field(
        default=SecretStr(""), env="EVIDENCE_KEY_DEVIN"
    )
    EVIDENCE_KEY_CLAUDE_LAPTOP: SecretStr = Field(
        default=SecretStr(""), env="EVIDENCE_KEY_CLAUDE_LAPTOP"
    )
    EVIDENCE_GITHUB_ACTIONS_TOKEN: SecretStr = Field(
        default=SecretStr(""),
        env="EVIDENCE_GITHUB_ACTIONS_TOKEN",
        description="Backend-only repository token with GitHub Actions read access.",
    )

    @field_validator("DEBUG", "TESTING", mode="before")
    @classmethod
    def parse_boolean(cls, v: str | bool | None) -> bool:
        """
        Parse boolean values from environment variables.
        Handles empty strings, 'true'/'false', '1'/'0', etc.
        """
        if v is None or v == "":
            return False
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.lower() in ("true", "1", "yes", "on")
        return bool(v)

    @field_validator("SECRET_KEY", mode="after")
    @classmethod
    def validate_secret_key(cls, v: str) -> str:
        """
        Validate that SECRET_KEY is not the default value in production/staging.
        This prevents accidental deployment with an insecure secret key.
        """
        import os

        environment = os.getenv("ENVIRONMENT", "development").lower()
        if v == "your-secret-key-here" and environment in ("production", "staging"):
            raise ValueError(
                "SECRET_KEY must be explicitly set in production/staging environments. "
                'Generate a secure key with: python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )
        return v

    ALGORITHM: str = Field(
        default="HS256",
        env="JWT_ALGORITHM",
        description="Algorithm used for JWT token encoding/decoding",
    )

    # Fernet key for at-rest encryption of user-owned secrets
    # (US-019: OANDA API keys stored per user). Must be a
    # 32-byte-url-safe-base64 string — generate with:
    #     python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # Empty in local/dev by default so tests can inject a fresh key;
    # a `field_validator` below refuses empty in production/staging/UAT.
    FERNET_KEY: str = Field(
        default="",
        env="FERNET_KEY",
        description=(
            "Fernet key (base64) for encrypting per-user OANDA credentials at rest. "
            "REQUIRED in production/staging/UAT — generate a fresh one per environment "
            "and store in the secrets vault. NEVER commit."
        ),
    )

    @field_validator("FERNET_KEY", mode="after")
    @classmethod
    def validate_fernet_key(cls, v: str) -> str:
        """
        Fail fast at startup if `FERNET_KEY` isn't set in a persistent
        environment. Local dev / test can leave it blank — the secrets
        module will lazily generate a per-process ephemeral key for
        those cases, which is safe because dev/test databases hold no
        real user secrets.
        """
        import os

        environment = os.getenv("ENVIRONMENT", "development").lower()
        if not v and environment in ("production", "staging", "uat"):
            raise ValueError(
                "FERNET_KEY must be explicitly set in production/staging/UAT. "
                "Generate one with: "
                'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
            )
        return v

    # Database
    DATABASE_URL: str = Field(
        default="postgresql://agentfx:agentfx@localhost:5432/agentfx_dev",
        env="DATABASE_URL",
        description="Database connection URL",
    )

    # Test Database (for integration tests)
    # NOTE: Default port is 5432 to match local PostgreSQL installations
    # Docker test database uses port 5433 - set TEST_DATABASE_URL env var if using Docker
    TEST_DATABASE_URL: str = Field(
        default="postgresql://test_user:test_password@localhost:5432/agentfx_test",
        env="TEST_DATABASE_URL",
        description="Test database connection URL for integration tests",
    )

    @field_validator("DATABASE_URL", mode="before")
    def assemble_db_connection(cls, v: str, values: dict[str, Any]) -> str:
        """
        Automatically use test database when in testing mode.
        This ensures consistent database usage across all application components.
        """
        if isinstance(values, dict) and values.get("TESTING", False):
            test_url = values.get("TEST_DATABASE_URL")
            if test_url:
                return test_url
        return v

    TEST_DATABASE_HOST: str = Field(
        default="localhost",
        env="TEST_DATABASE_HOST",
        description="Test database host",
    )

    TEST_DATABASE_PORT: int = Field(
        default=5432,
        env="TEST_DATABASE_PORT",
        description="Test database port (default 5432 for local PostgreSQL, 5433 for Docker)",
    )

    TEST_DATABASE_NAME: str = Field(
        default="agentfx_test",
        env="TEST_DATABASE_NAME",
        description="Test database name",
    )

    TEST_DATABASE_USER: str = Field(
        default="test_user",
        env="TEST_DATABASE_USER",
        description="Test database username",
    )

    TEST_DATABASE_PASSWORD: str = Field(
        default="test_password",
        env="TEST_DATABASE_PASSWORD",
        description="Test database password",
    )

    # CORS
    BACKEND_CORS_ORIGINS: str = Field(
        default="http://localhost:5173,http://localhost:8000",
        description="List of allowed CORS origins (comma-separated)",
    )

    # Model Configuration - env_file is determined at import time based on ENVIRONMENT
    model_config = SettingsConfigDict(
        env_file=get_env_file(), env_file_encoding="utf-8", extra="ignore"
    )

    # Logging
    LOG_LEVEL: str = Field(
        default="INFO",
        env="LOG_LEVEL",
        description="Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
    )

    # OANDA API
    OANDA_ENV: Literal["practice", "live"] = Field(
        default="practice",
        env="OANDA_ENV",
        description="OANDA environment (practice/live)",
    )

    OANDA_API_KEY: str = Field(
        default="", env="OANDA_API_KEY", description="OANDA API key for authentication"
    )

    OANDA_ACCOUNT_ID: str = Field(
        default="",
        env="OANDA_ACCOUNT_ID",
        description="OANDA account ID for API access",
    )

    OANDA_API_HOST: str = Field(
        default="api-fxpractice.oanda.com",
        env="OANDA_API_HOST",
        description="OANDA REST API hostname",
    )

    OANDA_STREAMING_HOST: str = Field(
        default="stream-fxpractice.oanda.com",
        env="OANDA_STREAMING_HOST",
        description="OANDA Streaming API hostname",
    )

    # Candle Ingestion Worker
    INGESTION_ENABLED: bool = Field(
        default=True,
        env="INGESTION_ENABLED",
        description="Enable/disable background candle ingestion worker",
    )

    INGESTION_POLL_INTERVAL: int = Field(
        default=60,
        env="INGESTION_POLL_INTERVAL",
        description="Interval in seconds between candle ingestion cycles",
    )

    INGESTION_ALIGNMENT_BUFFER_SECONDS: int = Field(
        default=3,
        env="INGESTION_ALIGNMENT_BUFFER_SECONDS",
        description=(
            "Seconds after each minute boundary to wake the ingestion "
            "loop. OANDA usually has the closed bar within ~1s, but a "
            "bar is only in the DB once its combination has been "
            "polled, so close-to-complete latency is this buffer plus "
            "the bar's position in the poll cycle (just-closed "
            "combinations go first)."
        ),
    )

    INGESTION_POLL_CONCURRENCY: int = Field(
        default=4,
        env="INGESTION_POLL_CONCURRENCY",
        description=(
            "Max OANDA candle requests in flight per ingestion poll "
            "cycle. Higher shortens the cycle; keep well under OANDA's "
            "REST rate limit (the health check runs its own 4 workers)."
        ),
    )

    SIGNAL_TICK_OFFSET_SECONDS: int = Field(
        default=10,
        env="SIGNAL_TICK_OFFSET_SECONDS",
        description=(
            "Seconds after each granularity boundary to fire paper-run "
            "signal ticks. Should exceed INGESTION_ALIGNMENT_BUFFER_SECONDS "
            "+ the time to poll the just-closed combinations, so the bar "
            "is usually in the DB at the tick. It is not guaranteed: when "
            "the just-closed bar is still missing, the runner re-checks "
            "every 5s for up to 300s (AFX-87) before treating the tick as "
            "stale."
        ),
    )

    BACKFILL_DAYS: int = Field(
        default=7,
        env="BACKFILL_DAYS",
        description="Days of historical data to backfill on startup (default 7, set to 1825 for 5 years)",
    )

    CANDLE_INSTRUMENTS: str = Field(
        default="EUR_USD,GBP_USD,USD_JPY,AUD_USD,USD_CHF,USD_CAD",
        env="CANDLE_INSTRUMENTS",
        description="Comma-separated list of instruments to ingest",
    )

    CANDLE_GRANULARITIES: str = Field(
        default="M1,M5,M10,M30,H1,H4,H12,D,W,M",
        env="CANDLE_GRANULARITIES",
        description="Comma-separated list of granularities to ingest",
    )

    CANDLE_HEALTH_CHECK_INTERVAL: int = Field(
        default=3600,
        env="CANDLE_HEALTH_CHECK_INTERVAL",
        description="Seconds between gap detection/healing runs (0 to disable)",
    )
    GAP_REVERIFY_DAYS: int = Field(
        default=30,
        env="GAP_REVERIFY_DAYS",
        description="Days before re-checking a previously empty gap in case OANDA backfills",
    )

    MAX_GAPS_PER_HEALTH_CHECK: int = Field(
        default=500,
        env="MAX_GAPS_PER_HEALTH_CHECK",
        description="Maximum gaps to process per instrument/granularity per health check cycle",
    )

    # Notifications — email (Wilson 2026-08-31)
    # Replaced the earlier Slack webhook path — Slack push notifications
    # weren't reliably reaching Wilson's phone. Email via SMTP is the
    # interim channel until a proper mobile app ships. SMTP config is
    # deployment-set (Railway env vars); empty SMTP_HOST short-circuits
    # every call site so tests + unconfigured envs never leak.
    NOTIFICATIONS_ENABLED: bool = Field(
        default=True,
        env="NOTIFICATIONS_ENABLED",
        description=(
            "Master on/off for outbound notifications. Set to False in the "
            "test environment (conftest overrides this) so unit tests can't "
            "leak real emails. In production, keep True and control "
            "delivery via SMTP_HOST presence."
        ),
    )
    SMTP_HOST: str = Field(
        default="",
        env="SMTP_HOST",
        description=(
            "SMTP server hostname (e.g. smtp.sendgrid.net, smtp.gmail.com, "
            "smtp-mail.outlook.com). Empty = email notifications disabled."
        ),
    )
    SMTP_PORT: int = Field(
        default=587,
        env="SMTP_PORT",
        description="SMTP submission port. Default 587 (STARTTLS).",
    )
    SMTP_USER: str = Field(
        default="",
        env="SMTP_USER",
        description=(
            "SMTP auth username. For SendGrid this is literally 'apikey'; "
            "for Gmail/Outlook it's the sender address."
        ),
    )
    SMTP_PASSWORD: str = Field(
        default="",
        env="SMTP_PASSWORD",
        description=("SMTP auth password / API key / app password. Never logged."),
    )
    EMAIL_FROM: str = Field(
        default="",
        env="EMAIL_FROM",
        description=(
            "Envelope 'From' address for outbound alerts. Must be authorised "
            "by the SMTP provider (e.g. a SendGrid-verified sender)."
        ),
    )
    EMAIL_TO: str = Field(
        default="",
        env="EMAIL_TO",
        description=(
            "Recipient address(es) for paper-run alerts. Comma-separated "
            "for multiple. Empty = no recipient, notifications short-circuit."
        ),
    )
    # Legacy Slack config — kept for one release so old deployments don't
    # break on rollback. New code MUST NOT read it. Delete after v0.7.x.
    SLACK_WEBHOOK_URL: str = Field(
        default="",
        env="SLACK_WEBHOOK_URL",
        description=(
            "DEPRECATED: replaced by SMTP_* + EMAIL_* email notifications. "
            "Kept temporarily so rollbacks don't fail-fast on missing var."
        ),
    )

    # ─────────────────────────────────────────────────────────────────
    # Agent Fleet (v0.8.x) — see planning/ROADMAP.md
    # ─────────────────────────────────────────────────────────────────
    # Master toggle. Default FALSE on staging + production so the fleet
    # only runs where it's been explicitly enabled. UAT + dev default
    # to TRUE via .env.uat / .env.development so Wilson sees fleet
    # behaviour locally without touching staging config.
    AGENT_FLEET_ENABLED: bool = Field(
        default=False,
        env="AGENT_FLEET_ENABLED",
        description=(
            "v0.8.x master switch. When False, the orchestrator "
            "lifespan hook is a no-op; no agent ever fires. "
            "Keep False in staging/prod until Wilson approves the "
            "feat/agent-fleet → main merge (v0.8.3)."
        ),
    )

    # Per-agent model routing. Defaults are the cost-tuned mix in the
    # approved plan (Haiku for cheap PM daily brief, Sonnet for QA
    # analysis + Research digest, Opus for PE's code work). Env
    # overrides let Wilson re-pin without a code change if a model is
    # retired or priced differently.
    AGENT_PM_MODEL: str = Field(
        default="claude-haiku-4-5",
        env="AGENT_PM_MODEL",
        description="Portfolio Manager Agent model (daily brief).",
    )
    AGENT_PM_REVIEW_MODEL: str = Field(
        default="claude-sonnet-5",
        env="AGENT_PM_REVIEW_MODEL",
        description="Portfolio Manager weekly factory review model (fleet daily budget).",
    )
    AGENT_QA_MODEL: str = Field(
        default="claude-sonnet-5",
        env="AGENT_QA_MODEL",
        description="Quant Analyst Agent model (divergence reports).",
    )
    AGENT_QA_MEMORY_MAX_TOKENS: int = Field(
        default=50000,
        ge=1,
        description="Full-case recall input limit before index-assisted QA recall.",
    )
    AGENT_QA_POOL_COOLING_DOWN_THRESHOLD: int = Field(
        default=3,
        env="AGENT_QA_POOL_COOLING_DOWN_THRESHOLD",
        description=(
            "QA tech-health flags the OANDA pool when more than this many "
            "sub-accounts are COOLING_DOWN (AFX-8)."
        ),
    )
    AGENT_PE_MODEL: str = Field(
        default="claude-opus-5",
        env="AGENT_PE_MODEL",
        description="Platform Engineer Agent model (code work, via Managed Agents).",
    )
    AGENT_RA_MODEL: str = Field(
        default="claude-sonnet-5",
        env="AGENT_RA_MODEL",
        description="Research Agent model (weekly literature digest).",
    )

    # Budget caps. Enforced by the orchestrator at call time — if the
    # per-day USD estimate for an agent exceeds its daily cap, the
    # orchestrator skips that run and emails Wilson. The monthly cap is
    # a soft tripwire that triggers an email alert; it does NOT halt
    # agents by itself (hard caps live on the daily knob).
    AGENT_FLEET_DAILY_USD_CAP: float = Field(
        default=2.00,
        env="AGENT_FLEET_DAILY_USD_CAP",
        description=(
            "Hard daily per-fleet USD cap. ~$2/day = ~$60/mo ceiling, "
            "leaving headroom for Wilson's $20-30/mo target with "
            "typical day-to-day underspend. Exceeding this skips the "
            "next scheduled run and sends an email."
        ),
    )
    AGENT_FLEET_MONTHLY_USD_ALERT: float = Field(
        default=20.00,
        env="AGENT_FLEET_MONTHLY_USD_ALERT",
        description=(
            "Soft monthly spend trip-wire. On crossing this value "
            "Wilson gets a one-shot email alert; the fleet keeps "
            "running until the hard daily cap kicks in."
        ),
    )

    # Fleet attribution — which user owns PM-authored artefacts
    # (evolution runs, future paper deployments). Without this, PM
    # creates runs with `created_by=NULL` and the owning user never
    # sees them in the RBAC-scoped UI listing. Set on Railway staging
    # and in `.env.uat` to the operator's platform email.
    AGENT_FLEET_OWNER_EMAIL: str = Field(
        default="",
        env="AGENT_FLEET_OWNER_EMAIL",
        description=(
            "Platform email of the fleet operator (Wilson). PM-authored "
            "evolution runs are attributed to this user so they appear "
            "in the operator's RBAC-scoped listing. Empty string means "
            "PM runs stay fleet-scoped (`created_by=NULL`), visible only "
            "to ADMINs via `scope=all`."
        ),
    )

    # PE Managed Agents workspace (v0.8.1 C.2 Phase 2) — False by default
    # until the Anthropic SDK integration is wired and verified. With the
    # flag off, PE keeps emailing proposals; with it on, HIGH-confidence
    # proposals dispatch to a workspace that opens a PR into `main`.
    AGENT_PE_WORKSPACE_ENABLED: bool = Field(
        default=False,
        env="AGENT_PE_WORKSPACE_ENABLED",
        description=(
            "If true, PE routes HIGH-confidence proposals to the "
            "Managed Agents workspace adapter (PR into `main`). "
            "If false (default), every proposal stays on the email path."
        ),
    )
    AGENT_PE_WORKSPACE_MAX_PER_DAY: int = Field(
        default=2,
        env="AGENT_PE_WORKSPACE_MAX_PER_DAY",
        description=(
            "Hard cap on PE workspace dispatches per UTC day. Counts "
            "every attempt (success / failure / stub) so a looping "
            "proposal can't chew the daily budget."
        ),
    )
    AGENT_PE_WORKSPACE_MAX_TOKENS_PER_SESSION: int = Field(
        default=100_000,
        env="AGENT_PE_WORKSPACE_MAX_TOKENS_PER_SESSION",
        description=(
            "Token cap for one turn of a PE session (the first dispatch, "
            "or one resume for review feedback, a CI fix or a Linear "
            "reply), applied separately to input and output tokens "
            "(`sessions.retrieve().usage` minus the totals when the turn "
            "began). A running Managed Agents session over either cap is "
            "interrupted + archived, marked WORKSPACE_FAILED, and its "
            "Linear issue recovered. 0 disables."
        ),
    )
    AGENT_PE_WORKSPACE_DAILY_USD_CAP: float = Field(
        default=3.00,
        env="AGENT_PE_WORKSPACE_DAILY_USD_CAP",
        description=(
            "Daily USD cap on container-time + LLM cost across all PE "
            "workspace dispatches. New dispatches refuse when the "
            "cumulative cost for the UTC day would exceed this."
        ),
    )
    AGENT_PE_MAX_CI_FIX_ATTEMPTS: int = Field(
        default=3,
        env="AGENT_PE_MAX_CI_FIX_ATTEMPTS",
        description=(
            "Maximum number of CI-failure fix rounds the backend will send "
            "back to a PE session (or successor on the same branch) before "
            "blocking the ticket on Wilson with the failing output (AFX-183)."
        ),
    )
    GITHUB_TOKEN: str = Field(
        default="",
        env="GITHUB_TOKEN",
        description=(
            "Fine-grained GitHub PAT scoped to `widarecu/agentfx` only "
            "(Contents: write, Pull requests: write, Metadata: read). "
            "Sent on every Managed Agents `sessions.create` as the "
            "`github_repository` resource's `authorization_token`, which "
            "is what lets `git push` work inside the sandbox (AFX-73). "
            "Empty string disables the real adapter (stub falls "
            "through). Never logged; redacted from run summaries."
        ),
    )
    AGENT_REVIEWER_ENABLED: bool = Field(
        default=False, validation_alias="AGENT_REVIEWER_ENABLED"
    )
    AGENT_REVIEWER_GITHUB_APP_CLIENT_ID: str = Field(
        default="", validation_alias="AGENT_REVIEWER_GITHUB_APP_CLIENT_ID"
    )
    AGENT_REVIEWER_GITHUB_APP_PRIVATE_KEY: str = Field(
        default="", validation_alias="AGENT_REVIEWER_GITHUB_APP_PRIVATE_KEY"
    )
    AGENT_REVIEWER_GITHUB_LOGIN: str = Field(
        default="agentfx-reviewer[bot]", validation_alias="AGENT_REVIEWER_GITHUB_LOGIN"
    )
    AGENT_REVIEWER_MODEL: str = Field(
        default="", validation_alias="AGENT_REVIEWER_MODEL"
    )
    AGENT_REVIEWER_POLL_SECONDS: int = Field(
        default=300, ge=1, validation_alias="AGENT_REVIEWER_POLL_SECONDS"
    )
    AGENT_REVIEWER_MAX_REVIEWS_PER_DAY: int = Field(
        default=60, ge=0, validation_alias="AGENT_REVIEWER_MAX_REVIEWS_PER_DAY"
    )
    AGENT_REVIEWER_MAX_USD_PER_DAY: float = Field(
        default=40.0,
        ge=0,
        allow_inf_nan=False,
        validation_alias="AGENT_REVIEWER_MAX_USD_PER_DAY",
    )
    AGENT_REVIEWER_MAX_ATTEMPTS: int = Field(
        default=3, ge=1, validation_alias="AGENT_REVIEWER_MAX_ATTEMPTS"
    )
    AGENT_REVIEWER_MAX_DIFF_CHARS: int = Field(
        default=180_000, ge=1, validation_alias="AGENT_REVIEWER_MAX_DIFF_CHARS"
    )
    AGENT_REVIEWER_MAX_PROMPT_CHARS: int = Field(
        default=360_000, ge=1, validation_alias="AGENT_REVIEWER_MAX_PROMPT_CHARS"
    )

    AGENT_PE_GITHUB_APP_CLIENT_ID: str = Field(
        default="",
        env="AGENT_PE_GITHUB_APP_CLIENT_ID",
        description=(
            "Client ID of the `agentfx-pe` GitHub App (AFX-172). With the "
            "private key, lets each PE dispatch mint a one-hour token "
            "restricted to this repository, so the hosted PE pushes as "
            "`agentfx-pe[bot]` instead of Wilson. Both settings empty = "
            "the personal GITHUB_TOKEN is used as before; only one set = "
            "dispatch refused as a configuration error."
        ),
    )
    AGENT_PE_GITHUB_APP_PRIVATE_KEY: str = Field(
        default="",
        env="AGENT_PE_GITHUB_APP_PRIVATE_KEY",
        description=(
            "Full PEM text of the `agentfx-pe` App's private key (literal "
            "backslash-n sequences are accepted for newlines). Secret; "
            "never logged."
        ),
    )
    AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID: str = Field(
        default="",
        env="AGENT_PE_GITHUB_VAULT_CREDENTIAL_ID",
        description=(
            "ID (`vcrd_...`, not a secret) of the vault's `GITHUB_TOKEN` "
            "environment-variable credential. With the GitHub App "
            "configured, each dispatch writes the minted token into it so "
            "the sandbox's `gh` acts as the App. Required when the App is "
            "configured (dispatch refused otherwise)."
        ),
    )
    AGENT_PE_LINEAR_VAULT_CREDENTIAL_ID: str = Field(
        default="",
        env="AGENT_PE_LINEAR_VAULT_CREDENTIAL_ID",
        description=(
            "ID of a `static_bearer` vault credential for "
            "`https://mcp.linear.app/mcp`. When set, each dispatch writes "
            "the PE Linear application's token into it so the connector "
            "acts as that app. Empty = the connector keeps its sign-in."
        ),
    )
    # Managed Agents (Beta) resource IDs — created once by the operator
    # via console or a setup script, then referenced per-dispatch. All
    # three must be set for ManagedAgentsAdapter to actually dispatch;
    # any missing → graceful degrade to stub-equivalent behaviour.
    AGENT_PE_WORKSPACE_AGENT_ID: str = Field(
        default="",
        env="AGENT_PE_WORKSPACE_AGENT_ID",
        description=(
            "ID of the pre-created Managed Agents agent config PE "
            "dispatches sessions against. Create via "
            "`client.beta.agents.create(...)` with Opus 5 + the "
            "agent_toolset_20260401 toolset + GitHub MCP server + the "
            "PE system prompt (see docs/pe-managed-agents-setup.md)."
        ),
    )
    AGENT_PE_WORKSPACE_ENVIRONMENT_ID: str = Field(
        default="",
        env="AGENT_PE_WORKSPACE_ENVIRONMENT_ID",
        description=(
            "ID of the Managed Agents environment (compute profile) "
            "used for PE sessions. Create via "
            "`client.beta.environments.create(...)`."
        ),
    )
    AGENT_PE_WORKSPACE_VAULT_ID: str = Field(
        default="",
        env="AGENT_PE_WORKSPACE_VAULT_ID",
        description=(
            "ID of the Managed Agents vault that holds the GitHub PAT "
            "credential. Create via `client.beta.vaults.create(...)` "
            "+ `vaults.credentials.create(...)`."
        ),
    )

    # Pluggable PE worker backend (AFX-79). Lets us route PE dispatches
    # to Claude Managed Agents (default) or Devin (devin.ai / Cognition
    # Labs) without changing call sites. Ships dark: without
    # AGENT_PE_BACKEND=devin AND DEVIN_API_KEY set, behaviour is
    # identical to pre-adapter-split.
    AGENT_PE_BACKEND: str = Field(
        default="managed_agents",
        env="AGENT_PE_BACKEND",
        description=(
            "Which worker backend PE dispatches to. One of: "
            "`managed_agents` (Anthropic Managed Agents, default) or "
            "`devin` (Cognition Labs). Unknown value → falls back to "
            "`managed_agents` with a warning."
        ),
    )
    AGENT_PE_BACKEND_ROUTE: str = Field(
        default="",
        env="AGENT_PE_BACKEND_ROUTE",
        description=(
            "Optional per-label backend routing, comma-separated "
            "`label:backend` pairs — e.g. `UX:devin,Portal:devin,"
            "Validator:managed_agents`. When a dispatch's spec carries "
            "a matching label, that backend wins over "
            "AGENT_PE_BACKEND. Unlisted labels fall through to the "
            "default."
        ),
    )
    DEVIN_API_KEY: str = Field(
        default="",
        env="DEVIN_API_KEY",
        description=(
            "Cognition Labs API credential for Devin. Service Key "
            "(prefix `cog_...`) is preferred over a Personal Access "
            "Token for programmatic clients. Required when "
            "AGENT_PE_BACKEND=devin OR any route points at devin — "
            "empty disables the Devin adapter (stub falls through). "
            "Never logged; never echoed in error messages."
        ),
    )
    DEVIN_ORG_ID: str = Field(
        default="",
        env="DEVIN_ORG_ID",
        description=(
            "Devin organization id (from the Cognition dashboard URL) "
            "used in the `/v3/organizations/{org_id}/sessions` endpoint. "
            "Required when AGENT_PE_BACKEND=devin."
        ),
    )
    DEVIN_MAX_ACU_PER_SESSION: int = Field(
        default=10,
        env="DEVIN_MAX_ACU_PER_SESSION",
        description=(
            "Per-session ACU cap sent on sessions.create. 1 ACU ≈ "
            "15 min of active Devin work; 10 ACU ≈ 2.5h of wall-clock. "
            "Belt-and-braces alongside the per-day USD cap."
        ),
    )
    DEVIN_ACU_USD_RATE: float = Field(
        default=2.25,
        env="DEVIN_ACU_USD_RATE",
        description=(
            "USD per ACU, used to convert `acu_consumed` from Devin's "
            "session payload into the `llm_usd` column on "
            "`agent_workspace_runs` for budget bookkeeping. Verify "
            "against Devin's actual PAYG rate at purchase; the "
            "default is the Nov-2026 third-party figure."
        ),
    )

    # Linear filing (AFX-11) — fleet files findings as Triage issues
    # instead of (or in addition to) emails. Dark by default: with
    # the flag off, agents keep their email path untouched.
    AGENT_LINEAR_ENABLED: bool = Field(
        default=False,
        env="AGENT_LINEAR_ENABLED",
        description=(
            "If true, QA findings are also filed into Linear Triage "
            "via `agentfx.integrations.linear_client` (as the "
            "'AgentFX QA' app), and the PE queue reads Ready work "
            "(as the 'AgentFX Platform Engineer' app). Email "
            "notifications continue regardless."
        ),
    )
    LINEAR_QA_CLIENT_ID: str = Field(
        default="",
        env="LINEAR_QA_CLIENT_ID",
        description=(
            "OAuth 2.0 client ID of the 'AgentFX QA' Linear application "
            "(client-credentials grant). The QA agent files Triage issues "
            "as this app user. Empty disables filing even if the flag is "
            "on. Never falls back to the Platform Engineer credentials."
        ),
    )
    LINEAR_QA_CLIENT_SECRET: str = Field(
        default="",
        env="LINEAR_QA_CLIENT_SECRET",
        description=(
            "OAuth 2.0 client secret pair for LINEAR_QA_CLIENT_ID. Never logged."
        ),
    )
    AGENT_LINEAR_TEAM_KEY: str = Field(
        default="AFX",
        env="AGENT_LINEAR_TEAM_KEY",
        description=(
            "Linear team key the fleet files into. Only one team "
            "today; placeholder for a future split."
        ),
    )
    AGENT_LINEAR_DAILY_CAP_PER_AGENT: int = Field(
        default=5,
        env="AGENT_LINEAR_DAILY_CAP_PER_AGENT",
        description=(
            "Hard daily cap on new Triage issues each agent (QA / PE "
            "/ PM / Research) can file per UTC day. Comments on "
            "existing dedupe matches do not count toward the cap."
        ),
    )

    # PE dispatch gates — Linear is the source of truth for what PE
    # picks up. These IDs come from the AFX team; mapping was pinned
    # on 2026-11-01 when the PE loop was rewritten to be Linear-driven
    # instead of DB-driven (see
    # `src/agentfx/agents/fleet/linear_pe_queue.py`).
    PE_LINEAR_READY_STATE_ID: str = Field(
        default="6e478120-c29c-4c74-948b-a57f3225793f",
        env="PE_LINEAR_READY_STATE_ID",
        description="Linear state id (type=unstarted) that PE reads from",
    )
    PE_LINEAR_IN_PROGRESS_STATE_ID: str = Field(
        default="7fcc84dc-1f85-44db-982a-03f6f89f3647",
        env="PE_LINEAR_IN_PROGRESS_STATE_ID",
        description=(
            "Linear state id PE transitions to on dispatch — acts as "
            "the atomic lock so parallel scans don't double-dispatch"
        ),
    )
    PE_LINEAR_AGENT_FILED_LABEL_ID: str = Field(
        default="2383c4d2-dc76-41d7-8e12-f903a37ce5cd",
        env="PE_LINEAR_AGENT_FILED_LABEL_ID",
        description=(
            "Linear label id for `agent-filed` — PE only picks up "
            "issues carrying this label, so human-filed work is "
            "left alone"
        ),
    )
    PE_LINEAR_NEEDS_WILSON_LABEL_ID: str = Field(
        default="28c066e1-70f6-41e5-8a64-8b0c7a9055d9",
        env="PE_LINEAR_NEEDS_WILSON_LABEL_ID",
        description=(
            "Linear label id for `needs-wilson` — PE applies this + "
            "comments when a dispatch keeps failing with the same "
            "signature, or a session opens a `[NEEDS DESIGN]` PR"
        ),
    )
    PE_LINEAR_MAX_DISPATCH_PER_SCAN: int = Field(
        default=3,
        env="PE_LINEAR_MAX_DISPATCH_PER_SCAN",
        description=(
            "Max new dispatches per PE scan tick. Keeps a backlog "
            "spike from fanning out all at once to Managed Agents."
        ),
    )

    # Linear Agent webhook receiver (AFX-66) — PE registered as a
    # Linear Agent app user; Linear POSTs AgentSessionEvent webhooks
    # here on delegation / @mention / comment reply. Phase 1 is
    # log-only (verify + persist). Phase 2 wires dispatch.
    LINEAR_AGENT_ENABLED: bool = Field(
        default=False,
        env="LINEAR_AGENT_ENABLED",
        description=(
            "If true, the POST /api/v1/integrations/linear/agent-webhook "
            "endpoint verifies + persists incoming Linear Agent events. "
            "If false, the endpoint ACKs with no processing. Dark launch "
            "default so staging only acts when explicitly enabled."
        ),
    )
    LINEAR_AGENT_WEBHOOK_SECRET: str = Field(
        default="",
        env="LINEAR_AGENT_WEBHOOK_SECRET",
        description=(
            "HMAC-SHA256 signing secret for the Linear Agent webhook, "
            "shown on the Application's webhook detail page in Linear. "
            "Used to verify the `Linear-Signature` header against the "
            "raw request body. Never logged."
        ),
    )
    LINEAR_AGENT_CLIENT_ID: str = Field(
        default="",
        env="LINEAR_AGENT_CLIENT_ID",
        description=(
            "OAuth 2.0 client ID of the 'AgentFX Platform Engineer' Linear "
            "application. Used to obtain actor=app tokens for agent "
            "activity and for the PE queue (reading Ready, claiming, "
            "commenting)."
        ),
    )
    LINEAR_AGENT_CLIENT_SECRET: str = Field(
        default="",
        env="LINEAR_AGENT_CLIENT_SECRET",
        description=(
            "OAuth 2.0 client secret pair for LINEAR_AGENT_CLIENT_ID. "
            "Required in Phase 2 for the client-credentials grant. "
            "Never logged."
        ),
    )

    PAPER_CATASTROPHIC_STOP_ACCOUNT_PCT: float = Field(
        default=0.05,
        gt=0,
        le=0.5,
        env="PAPER_CATASTROPHIC_STOP_ACCOUNT_PCT",
        description=(
            "Fraction of account balance targeted by the initial broker stop "
            "for paper trades with a minimum hold, subject to the 3x DSL stop floor "
            "and the half-entry-price distance cap."
        ),
    )

    # Paper forward-test live-eligibility contract defaults (AFX-154).
    # Locked onto each paper run at start time so pass criteria cannot
    # shift mid-run. Governs live-nomination eligibility only; never
    # auto-halts paper trading (CLAUDE.md rule 11).
    PAPER_FORWARD_TEST_MIN_TRADES: int = Field(
        default=100,
        ge=1,
        env="PAPER_FORWARD_TEST_MIN_TRADES",
        description=(
            "Minimum closed paper trades required before a paper run is "
            "eligible for live nomination."
        ),
    )
    PAPER_FORWARD_TEST_MIN_SHARPE: float = Field(
        default=1.0,
        env="PAPER_FORWARD_TEST_MIN_SHARPE",
        description=(
            "Minimum annualised daily Sharpe ratio required for a paper "
            "forward test to qualify for live nomination."
        ),
    )
    PAPER_FORWARD_TEST_MAX_DRAWDOWN: float = Field(
        default=0.10,
        gt=0.0,
        le=1.0,
        env="PAPER_FORWARD_TEST_MAX_DRAWDOWN",
        description=(
            "Maximum drawdown magnitude (fraction, e.g. 0.10 = 10% live cap) "
            "allowed during the paper forward test. Exceeding this fails "
            "live eligibility early without halting the paper run."
        ),
    )
    PAPER_FORWARD_TEST_MAX_DIVERGENCE: float = Field(
        default=0.30,
        gt=0.0,
        le=1.0,
        env="PAPER_FORWARD_TEST_MAX_DIVERGENCE",
        description=(
            "Maximum allowed Sharpe degradation fraction vs the genome's "
            "locked backtest OOS Sharpe (e.g. 0.30 = 30%)."
        ),
    )

    SOURCE_SHA: str = Field(
        default="",
        env="SOURCE_SHA",
        description=(
            "Git commit the running backend was built from, reported by "
            "/health so the Deploy workflow can verify staging. Leave unset: "
            "the deploy writes src/agentfx/SOURCE_SHA into the image. Set it "
            "only to override that file."
        ),
    )

    @property
    def instruments_list(self) -> list[str]:
        """Parse CANDLE_INSTRUMENTS into a list."""
        return [i.strip() for i in self.CANDLE_INSTRUMENTS.split(",") if i.strip()]

    @property
    def granularities_list(self) -> list[str]:
        """Parse CANDLE_GRANULARITIES into a list."""
        return [g.strip() for g in self.CANDLE_GRANULARITIES.split(",") if g.strip()]


# Create settings instance
settings = Settings()
