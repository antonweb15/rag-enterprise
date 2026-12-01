"""Tenant routing/resolution for the public multi-tenant (SaaS cloud) contour.

Exposes :class:`SqlAlchemyTenantResolver`, the DB-backed implementation of
:class:`rag_core.contracts.interfaces.BaseTenantResolver` that maps a public subdomain
``slug`` to a :class:`rag_core.contracts.models.TenantContext` and enforces license quotas.
"""

from __future__ import annotations

from rag_core.tenancy.resolver import SqlAlchemyTenantResolver, normalize_slug

__all__ = ["SqlAlchemyTenantResolver", "normalize_slug"]
