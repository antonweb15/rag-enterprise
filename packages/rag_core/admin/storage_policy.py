"""Total storage quota per tenant: platform hard ceiling + per-tenant quota (backoffice).

* ``Settings.storage_hard_max_gb`` - platform ceiling (env ``STORAGE_HARD_MAX_GB``).
* ``Tenant.config["storage_quota_gb"]`` - individual quota set by a vendor superadmin;
  when absent ``Settings.storage_default_quota_gb`` applies.

Usage is the sum of ``Document.doc_metadata["size_bytes"]`` of the tenant's documents.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Integer, func, select
from sqlalchemy.orm import Session

from rag_core.contracts.settings import Settings
from rag_core.db import models

STORAGE_CONFIG_KEY = "storage_quota_gb"
GB = 1024 * 1024 * 1024
MB = 1024 * 1024

QuotaSource = Literal["tenant", "tenant_default", "platform"]


@dataclass(frozen=True)
class StoragePolicy:
    quota_gb: int
    source: QuotaSource
    tenant_quota_gb: int | None
    default_quota_gb: int
    platform_quota_gb: int
    used_bytes: int
    documents_count: int
    warn_percent: int

    @property
    def quota_bytes(self) -> int:
        return self.quota_gb * GB

    @property
    def free_bytes(self) -> int:
        return max(0, self.quota_bytes - self.used_bytes)

    @property
    def used_percent(self) -> float:
        return round(self.used_bytes * 100 / self.quota_bytes, 1) if self.quota_bytes else 100.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "storage_quota_gb": self.quota_gb,
            "storage_quota_bytes": self.quota_bytes,
            "storage_used_bytes": self.used_bytes,
            "storage_free_bytes": self.free_bytes,
            "storage_used_percent": self.used_percent,
            "storage_warn": self.used_percent >= self.warn_percent,
            "storage_source": self.source,
            "storage_tenant_quota_gb": self.tenant_quota_gb,
            "storage_default_quota_gb": self.default_quota_gb,
            "storage_platform_quota_gb": self.platform_quota_gb,
            "documents_count": self.documents_count,
            "storage_description": describe_quota(self),
        }


def tenant_quota_override_gb(config: dict[str, Any] | None) -> int | None:
    raw = (config or {}).get(STORAGE_CONFIG_KEY)
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def resolve_storage_policy(
    settings: Settings,
    tenant_config: dict[str, Any] | None,
    used_bytes: int = 0,
    documents_count: int = 0,
) -> StoragePolicy:
    override = tenant_quota_override_gb(tenant_config)
    hard = settings.storage_hard_max_gb
    default = settings.storage_default_quota_gb
    wanted = override if override is not None else default
    source: QuotaSource = "tenant" if override is not None else "tenant_default"
    if wanted >= hard:
        wanted, source = hard, "platform"
    return StoragePolicy(
        quota_gb=wanted,
        source=source,
        tenant_quota_gb=override,
        default_quota_gb=default,
        platform_quota_gb=hard,
        used_bytes=used_bytes,
        documents_count=documents_count,
        warn_percent=settings.storage_warn_percent,
    )


def tenant_storage_usage(session: Session, tenant_id: UUID) -> tuple[int, int]:
    """(used_bytes, documents_count) for the tenant."""
    size = func.coalesce(models.Document.doc_metadata["size_bytes"].as_string().cast(Integer), 0)
    row = session.execute(
        select(func.coalesce(func.sum(size), 0), func.count(models.Document.id)).where(
            models.Document.tenant_id == tenant_id
        )
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


def load_storage_policy(session: Session, settings: Settings, tenant_id: UUID) -> StoragePolicy:
    tenant = session.get(models.Tenant, tenant_id)
    config = dict(tenant.config or {}) if tenant is not None else None
    used, count = tenant_storage_usage(session, tenant_id)
    return resolve_storage_policy(settings, config, used, count)


def _fmt_gb(n_bytes: int) -> str:
    return f"{n_bytes / GB:.2f}"


def describe_quota(policy: StoragePolicy) -> str:
    n = policy.quota_gb
    if policy.source == "tenant":
        who = (
            f"Storage quota {n} GB is set individually for your organization by the platform "
            f"superadministrator. Delete unneeded files or contact platform support to raise it."
        )
    elif policy.source == "tenant_default":
        who = (
            f"Standard storage quota {n} GB applies to your organization (no individual quota "
            f"set). Delete unneeded files or ask the platform superadministrator to raise it."
        )
    else:
        who = (
            f"Technical platform storage ceiling {n} GB (STORAGE_HARD_MAX_GB) - it cannot be "
            f"raised for a single organization. Delete unneeded files."
        )
    return f"Used {_fmt_gb(policy.used_bytes)} of {n} GB. {who}"


def storage_quota_error(
    policy: StoragePolicy, file_name: str, size_bytes: int, used_bytes: int
) -> dict[str, Any]:
    file_mb = round(size_bytes / MB, 1)
    return {
        "file_name": file_name,
        "status": "error",
        "http_status": 413,
        "code": "storage_quota_exceeded",
        "error": (
            f"File {file_name} ({file_mb} MB) does not fit into the organization storage: "
            f"{_fmt_gb(used_bytes)} of {policy.quota_gb} GB already used. "
            f"{describe_quota(policy).split('. ', 1)[1]}"
        ),
        "limit_source": policy.source,
        "quota_gb": policy.quota_gb,
        "used_bytes": used_bytes,
        "file_mb": file_mb,
    }
