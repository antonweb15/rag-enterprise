"""Pydantic V2 domain models of the core (`core/modules_spec.md` §1).

The full model set from the specification: licensing, tenants/users, documents/chunks,
search/generation, access control (groups/collections/ACL), the admin panel, the vendor
backoffice and observability.

All domain models forbid unknown fields (`extra="forbid"`): a payload with surplus keys is
rejected, which is a defense-in-depth measure at the contract boundary (no silent drift).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from rag_core.contracts.enums import (
    AccessLevel,
    AclPermission,
    ActivationCodeStatus,
    AdminRole,
    BackofficeRole,
    ChannelEventType,
    ChannelType,
    CustomerStatus,
    DeploymentMode,
    DocumentStatus,
    LicenseFeature,
    LicenseMode,
    LicensePlan,
    PrincipalType,
)


class CoreModel(BaseModel):
    """Shared base for all core domain models.

    `extra="forbid"` rejects surplus fields at the contract boundary (defense-in-depth, no
    silent drift). Enum members are kept as objects (not coerced to raw values) for type safety.
    """

    model_config = ConfigDict(extra="forbid")


# The canonical default feature set (reconciled between LicensePayload, LicenseIssueRequest
# and the DDL licenses.features DEFAULT). The Standard plan gets the base set.
# Delivery channels (WEB_WIDGET/TELEGRAM/REST_SSE/CLI) are NOT in the default and are granted
# separately on license issuance/upgrade: enabling a channel has an operational cost
# (a bot token, a widget config), and the right to a channel is an explicit vendor decision.
# It is an immutable tuple so the canonical default cannot be mutated in place by a caller;
# each model copies it into a fresh list via `default_factory`.
DEFAULT_LICENSE_FEATURES: tuple[LicenseFeature, ...] = (
    LicenseFeature.HYBRID_SEARCH,
    LicenseFeature.S3_CONNECTOR,
    LicenseFeature.FLASHRANK_RERANK,
)

# The canonical embedding model id, kept in one place (used by ChildChunk and Settings so the
# default never drifts between the contract and the runtime config).
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"


# --- Delivery channels (see core/channels.md) ---
class ChannelCapabilities(CoreModel):
    """Capabilities of a specific channel. Read ONLY at the channel boundary.

    The search business logic (retrieval) does NOT branch on them. The defaults are
    conservative: an absent/unknown capability does not break the render. Each adapter must
    have a contract test confirming the declared flags.
    """

    supports_streaming: bool = False
    supports_markdown: bool = False
    supports_citations: bool = False
    supports_feedback_buttons: bool = False
    supports_attachments: bool = False
    supports_reply_threading: bool = False
    supports_commands: bool = False
    supports_callback_payloads: bool = False
    supports_cancellation: bool = False
    max_message_length: int | None = None  # None = no limit / set by the adapter (Telegram = 4096)
    max_attachments_per_message: int = 0


class AttachmentRef(CoreModel):
    file_id: str  # identifier in the external channel or a storage_ref
    file_name: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None


class ChannelEvent(CoreModel):
    """A channel-neutral incoming event.

    Channel adapters must map native events into a ChannelEvent. The retrieval core accepts
    ONLY a ChannelEvent and knows nothing about the specific channel ('one input, two outputs').
    """

    event_type: ChannelEventType = ChannelEventType.TEXT_MESSAGE
    user_id: UUID
    tenant_id: UUID
    channel: ChannelType
    channel_user_id: str
    session_id: str | None = None
    text: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)  # callback_data, command arguments
    attachments: list[AttachmentRef] = Field(default_factory=list)
    created_at: datetime


# --- Typed branding (see core/channels.md §7) ---
class WidgetBranding(CoreModel):
    """Widget white-label. 100% controlled from the admin panel.

    NOTE: welcome_message/disclaimer are rendered as TEXT (not raw HTML), a CSP is mandatory on
    the widget; logo_url - only https + a Content-Type allowlist.
    """

    config_version: int = 1
    title: str | None = Field(None, max_length=120)
    subtitle: str | None = Field(None, max_length=200)
    logo_url: str | None = Field(None, pattern=r"^https://")  # images only (Content-Type checked)
    primary_color: str | None = Field(None, pattern=r"^#[0-9a-fA-F]{6}$")
    welcome_message: str | None = Field(None, max_length=1000)
    disclaimer: str | None = Field(None, max_length=500)
    # <=5 questions, <=120 chars each
    suggested_questions: list[Annotated[str, Field(max_length=120)]] = Field(
        default_factory=list, max_length=5
    )


class TelegramBranding(CoreModel):
    """Partial Telegram white-label.

    The avatar is NOT configured from the admin panel (only @BotFather; setMyPhoto does not
    exist in the Bot API).
    """

    config_version: int = 1
    bot_name: str | None = Field(None, max_length=64)  # setMyName
    description: str | None = Field(None, max_length=512)  # setMyDescription
    short_description: str | None = Field(None, max_length=120)  # setMyShortDescription
    # setMyCommands: {command: description}; Telegram limits
    commands: dict[Annotated[str, Field(max_length=32)], Annotated[str, Field(max_length=256)]] = (
        Field(default_factory=dict, max_length=100)
    )
    welcome_message: str | None = Field(None, max_length=1000)
    # photo - NOT configured from the admin panel (BotFather only)


class BrandingConfig(CoreModel):
    """The aggregating tenant branding model.

    Stored in tenants.config JSONB (additive-only, with config_version for migrating old
    tenants).
    """

    config_version: int = 1
    widget: WidgetBranding = Field(default_factory=WidgetBranding)
    telegram: TelegramBranding | None = None


# --- Licensing and tenant models ---
class LicensePayload(CoreModel):
    # license_id is canonically a UUID; in the signed token (JWT/PASETO) it is carried
    # as its string form (a claim), hence the type is str here. In the DB (licenses.id,
    # LicenseStatus/LicenseRevokeRequest/HeartbeatPayload) - UUID.
    license_id: str
    client_id: str
    plan: LicensePlan = LicensePlan.STANDARD
    mode: LicenseMode = LicenseMode.ONLINE_SUBSCRIPTION
    issued_at: datetime
    expires_at: datetime | None = None  # None for perpetual On-Premise licenses
    max_documents: int = 1000
    max_users: int = 10
    hardware_id: str | None = None
    telemetry_opt_out: bool = True
    # The single registry = LicenseFeature; default = DEFAULT_LICENSE_FEATURES.
    features: list[LicenseFeature] = Field(default_factory=lambda: list(DEFAULT_LICENSE_FEATURES))


class TenantContext(CoreModel):
    tenant_id: UUID
    slug: str
    name: str
    is_active: bool = True
    storage_type: str = "s3"
    s3_bucket: str | None = None
    s3_prefix: str | None = None
    allowed_origins: list[str] = Field(default_factory=list)  # strict domain list, no wildcard
    # --- Widget addressing (see services.api.widget_app) ---
    widget_snippet_enabled: bool = False  # /widget/v1.js served only when true
    # chat page https://{slug}.confessa.by/ : disabled | public | private
    widget_page_mode: Literal["disabled", "public", "private"] = "disabled"
    widget_allowed_emails: list[str] = Field(default_factory=list)  # private-mode email allowlist
    widget_allowed_domains: list[str] = Field(default_factory=list)  # private-mode domain allowlist


class WidgetAddressingSettings(CoreModel):
    """Admin-editable widget addressing settings for a tenant (admin panel "Widget" section).

    Mirrors the ``tenants.widget_*`` columns: the site-snippet toggle and the chat-page mode plus
    the private-mode email/domain allowlists.
    """

    widget_snippet_enabled: bool = False
    widget_page_mode: Literal["disabled", "public", "private"] = "disabled"
    widget_allowed_emails: list[str] = Field(default_factory=list)
    widget_allowed_domains: list[str] = Field(default_factory=list)


class WebWidgetSessionRequest(CoreModel):
    slug: str
    # Stage C: 'oidc' requires a valid id_token/assertion.
    # 'magic_link' (widget private mode): requires a valid one-time magic_token (email-gated).
    auth_mode: Literal["anonymous", "oidc", "magic_link"] = "anonymous"
    id_token: str | None = None  # OIDC id_token / SAML assertion (verified on the backend)
    magic_token: str | None = None  # one-time magic-link token (private mode)


class WebWidgetSessionResponse(CoreModel):
    session_token: str
    tenant_id: UUID
    expires_in: int = 3600
    auth_mode: Literal["anonymous", "oidc", "magic_link"] = "anonymous"
    # For 'oidc': subject + groups are placed into the session_token (JWT) on the backend after
    # IdP verification; the resulting access_level is recomputed from the groups/user.


# --- User and context models ---
class UserContext(CoreModel):
    user_id: UUID  # Mandatory ID from the users table (no uuid4 fallback)
    tenant_id: UUID  # ID of the bound tenant
    channel_user_id: str
    channel: ChannelType = ChannelType.TELEGRAM
    access_level: AccessLevel = AccessLevel.PUBLIC
    group_ids: list[UUID] = Field(default_factory=list)  # group membership (enterprise_acl)
    external_subject: str | None = None  # IdP subject (OIDC/SAML 'sub'), NULL for local/anonymous
    # IMPORTANT (invariant): access_level/group_ids are ALWAYS recomputed on the backend from
    # the DB (users/user_groups) and/or a verified IdP claim; NEVER from the request body.


# --- Document and chunk models ---
class RawDocument(CoreModel):
    id: UUID = Field(default_factory=uuid4)
    tenant_id: UUID
    source_type: str = "s3"
    source_uri: str
    content_hash: str
    language: str = "ru"
    access_level: AccessLevel = AccessLevel.PUBLIC
    raw_content: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ParentChunk(CoreModel):
    id: UUID = Field(default_factory=uuid4)
    tenant_id: UUID
    document_id: UUID
    content: str
    token_count: int
    chunk_index: int
    # denormalized from documents (cascade); defense-in-depth on direct parent hydration
    access_level: AccessLevel = AccessLevel.PUBLIC
    metadata: dict[str, Any] = Field(default_factory=dict)


class ChildChunk(CoreModel):
    id: UUID = Field(default_factory=uuid4)
    tenant_id: UUID
    parent_id: UUID
    content: str
    token_count: int
    chunk_index: int
    access_level: AccessLevel = AccessLevel.PUBLIC
    dense_embedding: list[float] | None = None
    sparse_embedding: dict[int, float] | None = None
    embedding_model_id: str = DEFAULT_EMBEDDING_MODEL
    embedding_version: int = 1


# --- Search and generation models ---
class RetrievalCandidate(CoreModel):
    child_id: UUID
    parent_id: UUID
    document_id: UUID
    content: str
    # Per-arm raw signals (populated by the vector store BEFORE fusion): cosine similarity for
    # the dense arm, the sparse/BM25 score for the lexical arm. Optional - an arm that did not
    # return the candidate leaves its score as None.
    dense_score: float | None = None
    sparse_score: float | None = None
    dense_rank: int | None = None
    sparse_rank: int | None = None
    # Populated by Retriever.fuse_rrf; 0.0 before fusion (an arm candidate carries no meaningful
    # value until RRF runs), so the store does not need to fabricate a placeholder.
    rrf_score: float = 0.0
    rerank_score: float | None = None


class GenerationCitation(CoreModel):
    citation_index: int  # The footnote index in the answer text [1], [2]
    chunk_id: UUID  # The real chunk UUID in child_chunks
    document_title: str
    source_uri: str
    page: int | None = None


class RAGResponse(CoreModel):
    answer: str
    citations: list[GenerationCitation] = Field(default_factory=list)
    confidence_passed: bool = True
    trace_id: str | None = None


# --- Access control models: groups / collections / ACL (Stage B, behind enterprise_acl) ---
class Group(CoreModel):
    id: UUID = Field(default_factory=uuid4)
    tenant_id: UUID
    name: str
    access_level: AccessLevel = AccessLevel.PUBLIC  # the group's base clearance level
    external_ref: str | None = None  # group id in the IdP (OIDC/SAML/SCIM), NULL for local
    created_at: datetime | None = None


class Collection(CoreModel):
    id: UUID = Field(default_factory=uuid4)
    tenant_id: UUID
    name: str
    access_level: AccessLevel = AccessLevel.PUBLIC
    parent_id: UUID | None = None  # collection hierarchy (knowledge bases/folders)
    created_at: datetime | None = None


class DocumentAclEntry(CoreModel):
    id: UUID = Field(default_factory=uuid4)
    tenant_id: UUID
    document_id: UUID
    principal_type: PrincipalType
    principal_id: UUID  # users.id | groups.id (by principal_type)
    permission: AclPermission = AclPermission.READ
    granted_by: UUID | None = None  # users.id of the admin (audit)


class AccessDecision(CoreModel):
    """The result of computing a subject's effective access to resources.

    IMPORTANT: for RAG the main contract is NOT a bool, but a SET/PREDICATE of allowed
    resources, applied BEFORE top-k/RRF (otherwise a post-filter breaks ranking and RRF).
    - effective_access_level - the maximum level among user.access_level and their groups.
    - allowed_document_ids - an explicit allowlist from the ACL (combined by OR with the level).
    - denied_document_ids - explicit denials (take priority; fail-closed on conflict).
    """

    effective_access_level: AccessLevel = AccessLevel.PUBLIC
    allowed_document_ids: list[UUID] | None = None  # None => level-only filter (ACL disabled)
    denied_document_ids: list[UUID] = Field(default_factory=list)


# --- Admin-panel models (see core/admin_panel.md) ---
class AdminConfig(CoreModel):
    """Runtime config for the single SPA build: mode differences without forks."""

    deployment_mode: DeploymentMode
    features: list[str] = Field(default_factory=list)  # 'tenant_management', 'license_activation'
    branding: dict[str, Any] = Field(default_factory=dict)
    api_version: str = "v1"


class DocumentUploadRequest(CoreModel):
    tenant_id: UUID
    file_name: str
    content_hash: str  # sha256, computed on the client for early deduplication
    size_bytes: int
    access_level: AccessLevel = AccessLevel.PUBLIC
    relative_path: str | None = None  # path inside the uploaded folder (webkitdirectory)


class DocumentListItem(CoreModel):
    id: UUID
    tenant_id: UUID | None = None
    source_uri: str
    file_name: str
    content_hash: str | None = None
    mime_type: str | None = None
    status: DocumentStatus
    access_level: AccessLevel = AccessLevel.PUBLIC
    size_bytes: int | None = None
    parent_chunk_count: int = 0
    child_chunk_count: int = 0
    error_message: str | None = None
    progress: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class ChunkView(CoreModel):
    """Parent/child chunk tree with safe vector stripping.

    `embedding`/`sparse_vector` are populated only for child chunks and only when the caller
    requests a single chunk with `include_vectors=True`; parents never carry vectors.
    """

    id: UUID
    chunk_type: Literal["parent", "child"]
    parent_id: UUID | None = None
    chunk_index: int
    token_count: int
    content: str
    access_level: AccessLevel = AccessLevel.PUBLIC
    embedding: list[float] | None = None
    sparse_vector: dict[int, float] | None = None
    embedding_model_id: str | None = None
    embedding_version: int | None = None
    created_at: datetime | None = None
    children: list[ChunkView] = Field(default_factory=list)


class LicenseActivationRequest(CoreModel):
    activation_code: str | None = None  # 'RAG-ENT-XXXX-YYYY-ZZZZ'
    license_token: str | None = None  # PASETO v4.public / JWT (Ed25519)
    license_file_b64: str | None = None  # the content of the uploaded .key file


class MachineFingerprint(CoreModel):
    # Composite, threshold-tolerant fingerprint: sha256 over several sorted host signals
    # (machine-id/MAC/arch/hostname/cpu-count), NOT a bare sha256(cpu_id + mac_addr). See
    # rag_core.licensing.hardware.compute_hardware_id (the single source of truth).
    hardware_id: str
    hostname: str
    collected_at: datetime


class LicenseStatus(CoreModel):
    """The source of truth for the license is only the backend. The frontend displays it as is."""

    is_valid: bool
    plan: LicensePlan
    mode: LicenseMode
    issued_at: datetime | None = None
    expires_at: datetime | None = None
    max_documents: int = 0
    max_users: int = 0
    used_documents: int = 0
    used_users: int = 0
    hardware_id: str | None = None
    last_heartbeat_at: datetime | None = None
    grace_period_expires_at: datetime | None = None
    restricted_mode: bool = False
    restricted_reason: str | None = None


class AuditLogEntry(CoreModel):
    id: UUID
    tenant_id: UUID | None = None
    actor_user_id: UUID | None = None
    actor_email: str | None = None
    action: str  # 'document.upload', 'document.delete', 'license.activate', ... (action type)
    object_type: str | None = None
    object_id: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class IngestQueueItem(CoreModel):
    document_id: UUID
    file_name: str
    status: DocumentStatus
    stage: str | None = None  # 'parsing' | 'splitting' | 'embedding' | 'upserting'
    retry_count: int = 0
    error_message: str | None = None
    updated_at: datetime


class DashboardStats(CoreModel):
    documents_total: int = 0
    documents_by_status: dict[DocumentStatus, int] = Field(default_factory=dict)
    child_chunks_total: int = 0
    storage_bytes_used: int = 0
    queries_last_24h: int = 0
    p95_retrieval_latency_ms: float | None = None


T = TypeVar("T")


class Page(CoreModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    per_page: int
    pages: int


class AdminUserRead(CoreModel):
    id: UUID
    tenant_id: UUID | None = None
    email: str
    role: AdminRole
    is_active: bool = True
    is_superuser: bool = False
    is_verified: bool = True
    totp_enabled: bool = False
    created_at: datetime
    updated_at: datetime


class AdminUserCreate(CoreModel):
    email: str
    password: str
    role: AdminRole = AdminRole.VIEWER
    tenant_id: UUID | None = None


class AdminUserUpdate(CoreModel):
    role: AdminRole | None = None
    is_active: bool | None = None
    password: str | None = None


class AdminLoginRequest(CoreModel):
    email: str
    password: str
    totp_code: str | None = None


class AdminLoginResponse(CoreModel):
    user: AdminUserRead
    csrf_token: str
    message: str = "ok"
    # True when the session is MFA-limited: the admin must still enrol 2FA (TOTP) before the
    # panel grants access to protected endpoints. The SPA renders the enrolment screen in this case.
    mfa_required: bool = False


class TwoFactorSetupResponse(CoreModel):
    secret: str
    otpauth_uri: str


class TwoFactorVerifyRequest(CoreModel):
    code: str


class DocumentReclassifyRequest(CoreModel):
    access_level: AccessLevel


class UserRead(CoreModel):
    id: UUID
    tenant_id: UUID | None = None
    channel_user_id: str
    channel: ChannelType
    access_level: AccessLevel
    is_active: bool
    user_metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class UserCreateRequest(CoreModel):
    channel_user_id: str
    channel: ChannelType = ChannelType.TELEGRAM
    access_level: AccessLevel = AccessLevel.PUBLIC
    is_active: bool = True
    user_metadata: dict[str, Any] = Field(default_factory=dict)


class UserUpdateRequest(CoreModel):
    access_level: AccessLevel | None = None
    is_active: bool | None = None
    user_metadata: dict[str, Any] | None = None


class GroupCreateRequest(CoreModel):
    name: str
    access_level: AccessLevel = AccessLevel.PUBLIC
    external_ref: str | None = None


class GroupMemberAddRequest(CoreModel):
    user_id: UUID


class CollectionCreateRequest(CoreModel):
    name: str
    access_level: AccessLevel = AccessLevel.PUBLIC
    parent_id: UUID | None = None


class DocumentAclCreateRequest(CoreModel):
    principal_type: PrincipalType
    principal_id: UUID
    permission: AclPermission = AclPermission.READ


class PlaygroundRetrieveRequest(CoreModel):
    query: str
    access_level: AccessLevel = AccessLevel.PUBLIC


class PlaygroundRetrieveResponse(CoreModel):
    candidates: list[RetrievalCandidate]
    effective_access_level: AccessLevel


# --- Vendor Backoffice & License Server (see core/vendor_backoffice.md, core/license_server.md) ---
class Customer(CoreModel):
    """Legal entity/buyer. SEPARATE from a tenant (technical installation).

    Relationship 1 customer : N tenants (a cloud tenant + box installations).
    """

    id: UUID
    legal_name: str
    display_name: str | None = None
    inn: str | None = None  # INN / tax id
    contact_email: str
    contact_phone: str | None = None
    contract_number: str | None = None
    status: CustomerStatus = CustomerStatus.TRIAL
    created_at: datetime
    updated_at: datetime


class ActivationCode(CoreModel):
    """A code like 'RAG-ENT-XXXX-YYYY-ZZZZ', issued by the vendor per order."""

    code: str  # 'RAG-ENT-XXXX-YYYY-ZZZZ'
    customer_id: UUID
    order_id: UUID | None = None
    plan: LicensePlan
    status: ActivationCodeStatus = ActivationCodeStatus.ISSUED
    redeemed_by_tenant_id: UUID | None = None
    expires_at: datetime | None = None
    created_at: datetime


class LicenseIssueRequest(CoreModel):
    """Vendor license ISSUANCE (as opposed to the self-service LicenseActivationRequest).

    Signing - only with the signing service's offline Ed25519 key, see core/license_server.md.
    """

    customer_id: UUID
    tenant_id: UUID
    plan: LicensePlan = LicensePlan.STANDARD
    mode: LicenseMode = LicenseMode.ONLINE_SUBSCRIPTION
    max_documents: int = 1000
    max_users: int = 10
    expires_at: datetime | None = None  # None => a perpetual box license
    hardware_id: str | None = None  # binding for an airgap box license
    # The same canonical default as LicensePayload and the DDL licenses.features.
    features: list[LicenseFeature] = Field(default_factory=lambda: list(DEFAULT_LICENSE_FEATURES))


class LicenseRevokeRequest(CoreModel):
    license_id: UUID
    reason: str


class BoxDeployment(CoreModel):
    """Registry of sold/deployed boxes (on-premise installations)."""

    id: UUID
    customer_id: UUID
    tenant_id: UUID | None = None
    image_version: str | None = None  # version of the delivered closed image
    delivered_at: datetime | None = None
    hardware_id: str | None = None
    last_heartbeat_at: datetime | None = None
    grace_period_expires_at: datetime | None = None
    restricted_mode: bool = False
    telemetry_opt_out: bool = True  # respected by the vendor; forwarding only when false
    observability_forward_enabled: bool = False


class ObservabilityConfig(CoreModel):
    """The cloud client's access to their Langfuse project (read-only Viewer).

    Stored in tenants.config as NON-SECRET: the password is never stored here.
    """

    url: str  # deep-link https://<host>/project/<project_id>
    username: str  # obs-<slug>@<domain>
    provisioned: bool = False  # project/user/key created in Langfuse


class TelemetryConsent(CoreModel):
    """Consent to telemetry/forwarding (see core/licensing_and_distribution.md §3.3)."""

    telemetry_opt_out: bool = True
    observability_forward_enabled: bool = False


class TraceContext(CoreModel):
    """Mandatory attributes of every trace (see core/eval_and_ops.md §2.3)."""

    tenant_id: UUID
    environment: DeploymentMode = DeploymentMode.SAAS_CLOUD
    deployment_id: UUID | None = None  # for on_premise_box
    channel: ChannelType = ChannelType.WEB_WIDGET
    session_id: UUID | str | None = None
    user_id: UUID | None = None
    access_level: AccessLevel = AccessLevel.PUBLIC
    license_id: UUID | None = None


class HeartbeatPayload(CoreModel):
    """Periodic installation heartbeat (see core/license_server.md §4.2).

    Only anonymized aggregates; texts/documents/PII are not transmitted.
    """

    license_id: UUID
    hardware_id: str
    version: str  # the box's image_version
    requests_last_period: int = 0
    uptime_seconds: int = 0
    p95_latency_ms: float | None = None
    telemetry_opt_out: bool = True


class ImpersonationGrant(CoreModel):
    """Break-glass entry of a vendor employee into a foreign tenant. Every entry - to the audit."""

    backoffice_user_id: UUID
    target_tenant_id: UUID
    reason: str
    expires_at: datetime  # a short-lived scope (minutes/hours)


# --- Backoffice user model + request/response contracts (core/vendor_backoffice.md §3, §5) ---
class BackofficeUserRead(CoreModel):
    """Vendor staff account (SEPARATE from the tenant AdminUser; never mixed)."""

    id: UUID
    email: str
    role: BackofficeRole = BackofficeRole.SUPPORT
    is_active: bool = True
    totp_enabled: bool = False
    created_at: datetime
    updated_at: datetime


class BackofficeUserCreate(CoreModel):
    email: str
    password: str
    role: BackofficeRole = BackofficeRole.SUPPORT


class BackofficeLoginRequest(CoreModel):
    email: str
    password: str
    totp_code: str | None = None


class BackofficeLoginResponse(CoreModel):
    user: BackofficeUserRead
    csrf_token: str
    message: str = "ok"


class CustomerCreateRequest(CoreModel):
    legal_name: str
    contact_email: str
    display_name: str | None = None
    inn: str | None = None
    contact_phone: str | None = None
    contract_number: str | None = None
    status: CustomerStatus = CustomerStatus.TRIAL


class ActivationCodeCreateRequest(CoreModel):
    customer_id: UUID
    plan: LicensePlan = LicensePlan.STANDARD


class Order(CoreModel):
    """Minimal order/billing skeleton linked to an external provider (Stripe/Paddle/manual)."""

    id: UUID
    customer_id: UUID
    plan: LicensePlan
    amount_minor: int | None = None
    currency: str = "RUB"
    status: str = "pending"
    external_provider: str | None = None
    external_ref: str | None = None
    created_at: datetime
    updated_at: datetime


class LicenseExtendRequest(CoreModel):
    expires_at: datetime


class LicenseUpgradeRequest(CoreModel):
    plan: LicensePlan
    max_documents: int | None = None
    max_users: int | None = None
    features: list[LicenseFeature] | None = None


class ImpersonationRequest(CoreModel):
    """Request body for a break-glass impersonation grant (the actor is taken from the session)."""

    reason: str
    ttl_seconds: int = 900  # short-lived scope, default 15 minutes


class VendorDashboard(CoreModel):
    """Cross-tenant vendor overview (see core/vendor_backoffice.md §5 /dashboard)."""

    customers_total: int = 0
    tenants_total: int = 0
    boxes_total: int = 0
    stale_boxes: int = 0  # installations with a silent heartbeat beyond the threshold
    licenses_active: int = 0
    licenses_revoked: int = 0
    activation_codes_pending: int = 0


# --- SaaS tenant lifecycle (Stage N; core/vendor_backoffice.md, IMPLEMENTATION_PLAN.md §N) ---
# A tenant slug is a single DNS label (RFC 1035): lowercase letters/digits/hyphens, no leading or
# trailing hyphen, 1-63 chars.
_SLUG_PATTERN = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
# Service labels that must never be handed out as a tenant slug: they collide with apex helpers
# (`www`), reserved future routes (`api`, `app`) or the admin contour (`admin`).
_RESERVED_SLUGS = frozenset({"www", "api", "app", "admin"})


class TenantProvisionRequest(CoreModel):
    """Atomic provisioning of a new SaaS tenant for an existing customer.

    Creates the tenant row, issues a signed license, provisions the Langfuse project and
    bootstraps the tenant admin user - all in a single transaction (IMPLEMENTATION_PLAN.md §N).
    """

    customer_id: UUID
    slug: str
    name: str
    admin_email: str
    admin_password: str
    plan: LicensePlan = LicensePlan.STANDARD
    mode: LicenseMode = LicenseMode.ONLINE_SUBSCRIPTION
    max_documents: int = 1000
    max_users: int = 10
    expires_at: datetime | None = None
    features: list[LicenseFeature] = Field(default_factory=lambda: list(DEFAULT_LICENSE_FEATURES))
    storage_type: str = "s3"
    s3_bucket: str | None = None
    allowed_origins: list[str] = Field(default_factory=list)

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        """Validates the tenant slug used as a DNS subdomain label and routing key.

        The slug becomes ``{slug}.<domain>`` (widget) and ``{slug}-admin.<domain>`` (admin), so it
        must be a single lowercase DNS label. The reserved ``-admin`` suffix is forbidden (it would
        collide with the admin contour and be silently truncated by ``normalize_slug``), and a small
        set of reserved service labels (apex helpers / future routes) cannot be taken by a tenant.
        """
        candidate = value.strip().lower()
        if not _SLUG_PATTERN.fullmatch(candidate):
            raise ValueError(
                "slug must be a single DNS label: lowercase a-z, 0-9 and hyphens, "
                "1-63 chars, not starting/ending with a hyphen"
            )
        if candidate.endswith("-admin"):
            raise ValueError("slug must not end with the reserved '-admin' suffix")
        if candidate in _RESERVED_SLUGS:
            raise ValueError(f"slug '{candidate}' is reserved and cannot be used for a tenant")
        return candidate

    @field_validator("admin_email")
    @classmethod
    def _validate_admin_email(cls, value: str) -> str:
        # Reject an obviously malformed admin email at the boundary (no email-validator dep).
        candidate = value.strip()
        if "@" not in candidate or candidate.startswith("@") or candidate.endswith("@"):
            raise ValueError("admin_email must be a valid email address")
        return candidate

    @field_validator("admin_password")
    @classmethod
    def _validate_admin_password(cls, value: str) -> str:
        # Enforce a minimal password policy up front instead of failing late in hash_password.
        if len(value) < 12:
            raise ValueError("admin_password must be at least 12 characters long")
        return value


class TenantProvisionResult(CoreModel):
    """Outcome of a successful tenant provisioning."""

    tenant_id: UUID
    customer_id: UUID
    license_id: UUID
    admin_user_id: UUID
    slug: str
    s3_prefix: str
    observability: ObservabilityConfig | None = None


class TenantExport(CoreModel):
    """Full export of a tenant's data handed to the client before legal deletion (152-FZ/GDPR)."""

    tenant_id: UUID
    slug: str
    exported_at: datetime
    # Table name -> list of serialized rows (UUID/datetime/bytes are tagged for round-trip).
    data: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    document_count: int = 0


class TenantOffboardRequest(CoreModel):
    """Request to offboard (terminate) a tenant: suspend -> export -> legal hard-delete."""

    tenant_id: UUID
    reason: str
    export_data: bool = True


class TenantOffboardResult(CoreModel):
    """Outcome of an offboarding: a receipt proving no remnants are left behind."""

    tenant_id: UUID
    export: TenantExport | None = None
    deleted_documents: int = 0
    storage_purged: bool = False
    observability_deprovisioned: bool = False


class TenantBackupResult(CoreModel):
    """Reference to a stored tenant backup (Supabase PITR / pg_dump analogue)."""

    tenant_id: UUID
    backup_ref: str
    created_at: datetime
    document_count: int = 0


class TenantRestoreRequest(CoreModel):
    """Request to restore a tenant from a previously created backup."""

    backup_ref: str
    # Refuse to clobber a still-existing tenant unless the caller opts in explicitly.
    overwrite: bool = False


class TenantRestoreResult(CoreModel):
    """Outcome of a restore: the restored tenant and the number of restored documents."""

    tenant_id: UUID
    restored_documents: int = 0
