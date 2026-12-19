"""Application settings (pydantic-settings) - the single source of runtime config.

`core/modules_spec.md` §1. Field names in UPPER case become the environment variable names
(see `.env.example`). `extra="ignore"` keeps the app tolerant to surplus env vars (unlike the
domain models, which forbid extra fields).
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from rag_core.contracts.enums import DeploymentMode
from rag_core.contracts.models import DEFAULT_EMBEDDING_MODEL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Deployment & Licensing
    deployment_mode: DeploymentMode = DeploymentMode.SAAS_CLOUD
    license_key: str | None = None
    license_public_key: str | None = None
    license_server_url: str | None = "https://license.your-rag-domain.com"

    # Vendor Backoffice & License Server (ONLY on the vendor side; NOT in the Box artifact).
    # See core/vendor_backoffice.md, core/license_server.md.
    backoffice_enabled: bool = False  # a separate vendor contour/--app; always False on the client
    backoffice_host: str = "127.0.0.1"  # a separate host/port, do not mix with the admin panel
    backoffice_port: int = 8090
    backoffice_rate_limit_per_minute: int = 60  # a separate (private) policy for backoffice
    backoffice_totp_required: bool = True  # 2FA mandatory for all backoffice roles
    # The private Ed25519 license-signing key is NOT stored in the web/DB: only in the signing
    # service / HSM / KMS.
    license_signing_service_url: str | None = None  # the signing-service endpoint
    license_crl_url: str | None = None  # the revocation list for an online revocation check

    # Supabase / Postgres
    supabase_url: str | None = None
    supabase_service_role_key: str | None = None
    # The administrative connection (Alembic migrations, ingest workers, backoffice).
    # A role with BYPASSRLS (service_role / postgres) is NEVER used for user-retrieval:
    # a superuser/BYPASSRLS bypasses RLS (see storage_schema.md §4).
    postgres_dsn: str = "postgresql://postgres:postgrespassword@localhost:5432/postgres"
    # The user-retrieval connection: the app_user role (NOBYPASSRLS, a member of authenticated) -
    # otherwise the tenant_isolation_* policies will not apply and will return 0 rows.
    postgres_app_dsn: str | None = None

    # S3 Object Storage (Cloudflare R2 / MinIO / Selectel / AWS)
    s3_endpoint_url: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    s3_default_bucket: str = "enterprise-rag-documents"
    s3_region_name: str = "auto"

    # LLM & Embedder
    groq_api_key: str | None = None
    gemini_api_key: str | None = None
    ollama_base_url: str = "http://localhost:11434"
    # Model identifiers per provider (overridable via env; providers can be re-pointed to a new
    # upstream model name without a code change when a provider deprecates/rotates its catalogue).
    groq_model: str = "openai/gpt-oss-120b"
    gemini_model: str = "gemini-3.5-flash"
    ollama_model: str = "qwen2.5:3b"
    # Local model on CPU is slow: generous per-call timeout (the default 60s is too short).
    ollama_timeout: float = 300.0
    # Ollama defaults num_ctx to 4096, shorter than our RAG prompt; raise the window.
    ollama_num_ctx: int = 8192
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    embedding_batch_size: int = 32
    # The ACTIVE embedding version stamped on every newly-ingested chunk. Bumping it is the atomic
    # re-embedding switch (core/architecture.md §3 / IMPLEMENTATION_PLAN.md Stage D): new ingests
    # write this version, and `ReembeddingService.reembed_corpus` backfills the corpus to it in
    # batches while old rows stay queryable; the retrieval layer (Stage E) filters by the active
    # version, so flipping this single value cuts over without mixed dimensions or search downtime.
    embedding_version: int = 1

    # Ingestion: token-aware Parent-Child splitter bounds (core/architecture.md §3) and the
    # durable-queue resilience policy (core/architecture.md §4). Single source of these values -
    # the pipeline/splitter/retry read them from here instead of hardcoding constants.
    chunk_parent_min_tokens: int = 800
    chunk_parent_max_tokens: int = 1200
    chunk_child_min_tokens: int = 150
    chunk_child_max_tokens: int = 250
    chunk_child_overlap_tokens: int = 30
    ingest_max_retries: int = 3
    ingest_retry_base_delay: float = 1.0
    ingest_retry_max_delay: float = 5.0
    file_watcher_debounce_seconds: float = 2.5

    # RAG Parameters
    retrieval_top_candidates: int = 30
    rrf_k: int = 60
    rrf_alpha: float = 0.6
    rrf_beta: float = 0.4
    confidence_threshold: float = 0.35
    # number of dialog turns (K) to retain in condensation context (1 turn = 2 messages)
    max_history_turns: int = 5
    generation_temperature: float = 0.1  # determinism/factuality of RAG; recommended <= 0.3
    generation_max_tokens: int = 768  # the LLM answer token limit
    generation_max_context_tokens: int = 4000  # maximum token budget for retrieved context chunks

    # Channels (see core/channels.md)
    telegram_bot_token: str | None = None  # by default ONE shared bot; a separate bot - paid

    # Email channel (vendor-neutral SMTP + STARTTLS; see rag_core.notifications.email).
    # Backs the widget private-mode magic-link flow. Production relay is Brevo, but any SMTP
    # server works; boevye creds live ONLY in the server-side /opt/rag/.env (never committed).
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None  # envelope/From address (verified sender/domain in the relay)
    smtp_from_name: str = "Confessa"

    # Public base URL template for tenant subdomains ({slug}.confessa.by). Used to build the
    # magic-link absolute URL in the email. `{slug}` is substituted at send time.
    widget_public_base_url: str = "https://{slug}.confessa.by"
    # Magic-link one-time token TTL (short-lived, signed via create_session_jwt).
    widget_magic_link_ttl_seconds: int = 900

    # Admin Panel & Session Auth (see core/admin_panel.md)
    admin_host: str = "127.0.0.1"  # in Box mode the port is not published outward
    admin_port: int = 8080
    admin_static_dir: str | None = "apps/admin/dist"  # serving the SPA as StaticFiles (Box)
    jwt_secret: str | None = None  # HS256, per-install, >= 32 bytes; generated on first start
    session_cookie_name: str = "rag_admin_session"
    session_ttl_seconds: int = 86400  # 24h; rolling-refreshed on each /auth/me (keeps users in)
    session_cookie_secure: bool = True  # HttpOnly + Secure + SameSite=Lax, NOT localStorage
    session_cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    # Cookie Domain= attribute. Default None -> host-only cookie (Box / single host). In the SaaS
    # cloud set `.confessa.by` so a session minted on the apex (login) is also valid on every
    # tenant subdomain ({tenant}-admin.confessa.by); logout clears it with the same Domain=.
    session_cookie_domain: str | None = None
    csrf_enabled: bool = True
    totp_required_for_admin: bool = True
    admin_rate_limit_per_minute: int = 120  # the private policy (separate from the public widget)
    widget_rate_limit_per_minute: int = 20  # the public policy
    # Document upload limits (see packages/rag_core/admin/upload_policy.py).
    # Hard platform ceiling: no tenant override can exceed it (anti-abuse guard).
    upload_hard_max_mb: int = Field(default=2048, ge=1)
    # Per-file limit for tenants without an individual override set by a superadmin.
    upload_default_max_mb: int = Field(default=500, ge=1)
    upload_max_files_per_request: int = Field(default=20, ge=1)
    # Total storage quota per tenant (see packages/rag_core/admin/storage_policy.py).
    storage_hard_max_gb: int = Field(default=1024, ge=1)
    storage_default_quota_gb: int = Field(default=20, ge=1)
    storage_warn_percent: int = Field(default=80, ge=1, le=100)

    @model_validator(mode="after")
    def _check_upload_limits(self) -> Settings:
        if self.upload_default_max_mb > self.upload_hard_max_mb:
            raise ValueError(
                f"UPLOAD_DEFAULT_MAX_MB ({self.upload_default_max_mb}) must not exceed "
                f"UPLOAD_HARD_MAX_MB ({self.upload_hard_max_mb})"
            )
        if self.storage_default_quota_gb > self.storage_hard_max_gb:
            raise ValueError(
                f"STORAGE_DEFAULT_QUOTA_GB ({self.storage_default_quota_gb}) must not exceed "
                f"STORAGE_HARD_MAX_GB ({self.storage_hard_max_gb})"
            )
        return self

    # Vector Store & Object Storage ports
    vector_store_provider: Literal["pgvector", "qdrant", "chroma"] = "pgvector"
    object_storage_provider: Literal["s3", "minio", "r2", "local"] = "s3"
    object_storage_local_root: str = "./data"

    # Observability (see core/eval_and_ops.md §2, core/admin_panel.md §11)
    langfuse_host: str = "https://cloud.langfuse.com"  # prod: vendor self-hosted; Cloud - dev only
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_project_id: str | None = None  # one project per tenant (model B)
    langfuse_disable_signup: bool = True  # self-signup disabled - access is granted by the vendor
    trace_sample_rate: float = 1.0  # the fraction of traces to record (cost control)
    trace_retention_days: int = 30
    trace_mask_fields: list[str] = Field(default_factory=lambda: ["password", "api_key", "token"])
    telemetry_opt_out: bool = True  # 152-FZ/GDPR: telemetry is disabled by default
    # CANONICAL flag name: forwarding of anonymized metrics/traces from Box to the vendor (opt-in).
    # The former name telemetry_forward_enabled is a deprecated alias and MUST NOT be used.
    observability_forward_enabled: bool = False
    # TWO DIFFERENT CONCEPTS - do not confuse:
    #   1) LicenseFeature.OBSERVABILITY_FORWARD ("observability_forward") - an ENTITLEMENT
    #      (a license right); it determines WHETHER forwarding to the vendor is allowed at all.
    #   2) Settings/BoxDeployment.observability_forward_enabled - the client's RUNTIME switch.
    #   Forwarding is enabled ONLY when both are true (AND telemetry_opt_out=False).

    # Identity / end-user SSO (Stage C; gated by the sso_oidc license feature)
    oidc_enabled: bool = False  # enabling the authenticated widget mode
    oidc_issuer: str | None = None  # the IdP URL (OIDC discovery)
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    oidc_jwks_url: str | None = None  # for offline verification of the id_token signature
    oidc_groups_claim: str = "groups"  # the name of the claim with the group list in id_token
