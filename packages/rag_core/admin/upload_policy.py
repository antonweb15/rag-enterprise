"""Document upload size policy: platform hard ceiling + per-tenant limit.

* ``Settings.upload_hard_max_mb`` - platform ceiling (env ``UPLOAD_HARD_MAX_MB``); nobody
  can exceed it, not even a superadmin override.
* ``Tenant.config["max_upload_mb"]`` - individual limit set by a vendor superadmin in the
  backoffice; when absent ``Settings.upload_default_max_mb`` applies.

The effective per-file limit is ``min(tenant_or_default, hard_max)``; ``source`` tells the
user *who* imposed it so error messages can explain how to get it raised.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from rag_core.contracts.settings import Settings

TENANT_CONFIG_KEY = "max_upload_mb"
MB = 1024 * 1024

LimitSource = Literal["tenant", "tenant_default", "platform"]

ALLOWED_UPLOAD_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".docx",
        ".doc",
        ".txt",
        ".md",
        ".html",
        ".htm",
        ".xlsx",
        ".csv",
        ".pptx",
        ".rtf",
        ".json",
    }
)


@dataclass(frozen=True)
class UploadPolicy:
    limit_mb: int
    source: LimitSource
    tenant_limit_mb: int | None
    default_limit_mb: int
    platform_limit_mb: int
    max_files: int

    @property
    def max_bytes(self) -> int:
        return self.limit_mb * MB

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_bytes": self.max_bytes,
            "limit_mb": self.limit_mb,
            "limit_source": self.source,
            "tenant_limit_mb": self.tenant_limit_mb,
            "default_limit_mb": self.default_limit_mb,
            "platform_limit_mb": self.platform_limit_mb,
            "max_files": self.max_files,
            "allowed_extensions": sorted(ALLOWED_UPLOAD_EXTENSIONS),
            "limit_description": describe_limit(self),
        }


def tenant_override_mb(config: dict[str, Any] | None) -> int | None:
    """Reads a valid positive override from ``Tenant.config`` (ignores garbage)."""
    raw = (config or {}).get(TENANT_CONFIG_KEY)
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def resolve_upload_policy(settings: Settings, tenant_config: dict[str, Any] | None) -> UploadPolicy:
    override = tenant_override_mb(tenant_config)
    hard = settings.upload_hard_max_mb
    default = settings.upload_default_max_mb
    wanted = override if override is not None else default
    source: LimitSource = "tenant" if override is not None else "tenant_default"
    if wanted >= hard:
        wanted, source = hard, "platform"
    return UploadPolicy(
        limit_mb=wanted,
        source=source,
        tenant_limit_mb=override,
        default_limit_mb=default,
        platform_limit_mb=hard,
        max_files=settings.upload_max_files_per_request,
    )


def describe_limit(policy: UploadPolicy) -> str:
    """Who imposed the limit and how to get it raised (shown in UI and error messages)."""
    n = policy.limit_mb
    if policy.source == "tenant":
        return (
            f"Limit {n} MB per file is set individually for your organization by the "
            f"platform superadministrator. To raise it, contact platform support."
        )
    if policy.source == "tenant_default":
        return (
            f"Standard limit {n} MB per file applies to your organization (no individual "
            f"limit set). The platform superadministrator can raise it on request."
        )
    return (
        f"Technical platform ceiling {n} MB per file (UPLOAD_HARD_MAX_MB) - it cannot be "
        f"raised for a single organization. Split the file into smaller parts."
    )


def file_too_large_error(policy: UploadPolicy, file_name: str, size_bytes: int) -> dict[str, Any]:
    file_mb = round(size_bytes / MB, 1)
    return {
        "file_name": file_name,
        "status": "error",
        "http_status": 413,
        "code": "file_too_large",
        "error": f"File {file_name} ({file_mb} MB) exceeds the limit. {describe_limit(policy)}",
        "limit_source": policy.source,
        "limit_mb": policy.limit_mb,
        "file_mb": file_mb,
    }
