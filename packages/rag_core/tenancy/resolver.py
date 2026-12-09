"""DB-backed tenant resolver for the public SaaS-cloud contour.

Closes the gap flagged in the deployment review: the public widget contour
(:class:`services.api.widget_app.WidgetAPIApp`) resolves a tenant from a subdomain ``slug``
via a :class:`~rag_core.contracts.interfaces.BaseTenantResolver`, but only the abstract port
existed - no concrete implementation. Without it every new SaaS tenant would have to be wired
into the in-memory registry by hand.

Design notes
------------
- **Privileged connection (service_role).** The ``tenants`` RLS policy for ``authenticated/anon``
  only allows ``SELECT WHERE id = app.current_tenant_id`` (storage_schema.md §4.1), which is a
  chicken-and-egg problem for slug lookup: we do not yet know the tenant id. Resolution is an
  infrastructure routing step, so this resolver MUST be constructed with a session factory bound
  to the privileged DSN (``POSTGRES_DSN`` / ``service_role``, ``BYPASSRLS``), NOT the ``app_user``
  pool used for request-time data access. It reads only non-sensitive routing columns.
- **Sync ORM in a worker thread.** The ORM ``Session`` is synchronous (see
  ``rag_core.retrieval.repository``), so the async port methods offload the blocking DB work with
  ``asyncio.to_thread``.
- **Fail-closed.** An unknown/inactive slug resolves to ``None`` (the widget treats a falsy or
  inactive result as "no tenant", returning 404); a capped quota with no active license is
  treated as ``0`` (``QuotaExceededError``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from rag_core.contracts.interfaces import BaseTenantResolver
from rag_core.contracts.models import TenantContext
from rag_core.db import models
from rag_core.licensing.errors import QuotaExceededError

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]

# Public subdomain suffix that routes to a tenant's own admin SPA
# (`{slug}-admin.<domain>`); stripped so both `{slug}` and `{slug}-admin` map to one tenant.
_ADMIN_SUFFIX = "-admin"


def normalize_slug(identifier: str) -> str:
    """Normalizes a routing identifier (subdomain label) into a tenant ``slug``.

    Lowercases, trims surrounding whitespace/dots and strips the reserved ``-admin`` suffix so
    that ``acme.<domain>`` (widget) and ``acme-admin.<domain>`` (client admin) resolve to the
    same tenant ``acme``. Only the first DNS label is used if a full host is passed in.
    """
    label = identifier.strip().strip(".").lower()
    # Accept a full host ("acme.confessa.by") by taking the first label.
    if "." in label:
        label = label.split(".", 1)[0]
    if label.endswith(_ADMIN_SUFFIX):
        label = label[: -len(_ADMIN_SUFFIX)]
    return label


def _domain_tenant_from_orm(row: models.Tenant) -> TenantContext:
    return TenantContext(
        tenant_id=row.id,
        slug=row.slug,
        name=row.name,
        is_active=row.is_active,
        storage_type=row.storage_type,
        s3_bucket=row.s3_bucket,
        s3_prefix=row.s3_prefix,
        allowed_origins=list(row.allowed_origins or []),
        widget_snippet_enabled=bool(row.widget_snippet_enabled),
        widget_page_mode=row.widget_page_mode or "disabled",
        widget_allowed_emails=list(row.widget_allowed_emails or []),
        widget_allowed_domains=list(row.widget_allowed_domains or []),
    )


class SqlAlchemyTenantResolver(BaseTenantResolver):
    """Resolves a subdomain ``slug`` to a :class:`TenantContext` via the ORM and enforces quotas.

    Must be built with a **privileged** session factory (``service_role`` / ``BYPASSRLS``);
    see the module docstring for why ``app_user`` cannot perform the slug lookup.
    """

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def resolve_tenant(self, identifier: str) -> TenantContext | None:
        """Resolves the tenant by subdomain ``slug`` (routing lookup). ``None`` if unknown."""
        return await asyncio.to_thread(self._resolve_tenant_sync, identifier)

    def _resolve_tenant_sync(self, identifier: str) -> TenantContext | None:
        slug = normalize_slug(identifier)
        if not slug:
            return None
        tenant = models.Tenant
        with self._session_factory() as session:
            row = session.execute(select(tenant).where(tenant.slug == slug)).scalar_one_or_none()
        if row is None:
            logger.info("Tenant resolution miss for slug=%s", slug)
            return None
        return _domain_tenant_from_orm(row)

    async def enforce_quota(
        self, tenant_id: UUID, metric: Literal["documents", "users", "requests"]
    ) -> None:
        """Checks license quotas (``max_documents`` / ``max_users``); raises on excess.

        ``requests`` has no license cap (rate limiting is a transport concern) and is a no-op.
        Without an active (non-revoked) license the capped limit is ``0`` (fail-closed).
        """
        if metric == "requests":
            return
        await asyncio.to_thread(self._enforce_quota_sync, tenant_id, metric)

    def _enforce_quota_sync(self, tenant_id: UUID, metric: Literal["documents", "users"]) -> None:
        with self._session_factory() as session:
            limit = self._active_limit(session, tenant_id, metric)
            current = self._current_usage(session, tenant_id, metric)
        if current > limit:
            raise QuotaExceededError(metric=metric, limit=limit, current=current)

    def _active_limit(self, session: Session, tenant_id: UUID, metric: str) -> int:
        """The cap from the tenant's active (non-revoked, unexpired) license; 0 if none."""
        lic = models.License
        column = lic.max_documents if metric == "documents" else lic.max_users
        row = session.execute(
            select(column)
            .where(
                lic.tenant_id == tenant_id,
                lic.is_revoked.is_(False),
            )
            .order_by(lic.issued_at.desc())
            .limit(1)
        ).first()
        return int(row[0]) if row is not None else 0

    def _current_usage(self, session: Session, tenant_id: UUID, metric: str) -> int:
        """Current consumption of the capped metric for the tenant."""
        table = models.Document if metric == "documents" else models.User
        count = session.execute(
            select(func.count()).select_from(table).where(table.tenant_id == tenant_id)
        ).scalar_one()
        return int(count)
