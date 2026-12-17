"""Tests for the DB-backed SaaS tenant resolver (``rag_core.tenancy.resolver``).

Covers:
1. ``normalize_slug`` - lowercasing, trimming, ``-admin`` suffix stripping, full-host handling.
2. ``resolve_tenant`` - active tenant hit, ``{slug}-admin`` and full-host forms, unknown miss.
3. ``enforce_quota`` - documents/users capped against the active license (raises
   ``QuotaExceededError`` on excess), ``requests`` no-op, no-license fail-closed.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from rag_core.db import models as orm
from rag_core.db.models import Base
from rag_core.licensing.errors import QuotaExceededError
from rag_core.tenancy.resolver import SqlAlchemyTenantResolver, normalize_slug


@pytest.fixture
def sm(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_engine(f"sqlite:///{tmp_path / 'resolver.db'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, class_=Session, expire_on_commit=False)


def _seed_tenant(
    sm: sessionmaker[Session],
    *,
    slug: str = "acme",
    is_active: bool = True,
) -> orm.Tenant:
    tenant = orm.Tenant(
        id=uuid4(),
        slug=slug,
        name=slug.title(),
        is_active=is_active,
        storage_type="s3",
        s3_bucket="confessa-docs",
        s3_prefix=None,
        allowed_origins=[f"https://{slug}.confessa.by"],
        config={},
    )
    with sm() as session, session.begin():
        session.add(tenant)
    return tenant


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("acme", "acme"),
        ("ACME", "acme"),
        ("  acme. ", "acme"),
        ("acme-admin", "acme"),
        ("acme.confessa.by", "acme"),
        ("acme-admin.confessa.by", "acme"),
        ("", ""),
    ],
)
def test_normalize_slug(raw: str, expected: str) -> None:
    assert normalize_slug(raw) == expected


@pytest.mark.asyncio
async def test_resolve_active_tenant(sm: sessionmaker[Session]) -> None:
    seeded = _seed_tenant(sm)
    resolver = SqlAlchemyTenantResolver(sm)

    resolved = await resolver.resolve_tenant("acme")
    assert resolved is not None
    assert resolved.tenant_id == seeded.id
    assert resolved.slug == "acme"
    assert resolved.is_active is True
    assert resolved.s3_bucket == "confessa-docs"
    assert resolved.allowed_origins == ["https://acme.confessa.by"]


@pytest.mark.asyncio
async def test_resolve_admin_and_full_host_forms(sm: sessionmaker[Session]) -> None:
    _seed_tenant(sm)
    resolver = SqlAlchemyTenantResolver(sm)

    for identifier in (
        "acme-admin",
        "acme.confessa.by",
        "acme-admin.confessa.by",
    ):
        resolved = await resolver.resolve_tenant(identifier)
        assert resolved is not None, identifier
        assert resolved.slug == "acme"


@pytest.mark.asyncio
async def test_resolve_unknown_returns_none(sm: sessionmaker[Session]) -> None:
    _seed_tenant(sm)
    resolver = SqlAlchemyTenantResolver(sm)

    assert await resolver.resolve_tenant("nope") is None
    assert await resolver.resolve_tenant("") is None


@pytest.mark.asyncio
async def test_resolve_inactive_tenant_is_returned_flagged(sm: sessionmaker[Session]) -> None:
    # The resolver returns the row; the caller (widget) enforces `is_active` fail-closed.
    _seed_tenant(sm, slug="paused", is_active=False)
    resolver = SqlAlchemyTenantResolver(sm)

    resolved = await resolver.resolve_tenant("paused")
    assert resolved is not None
    assert resolved.is_active is False


def _seed_license(
    sm: sessionmaker[Session],
    tenant_id: uuid4,  # type: ignore[valid-type]
    *,
    max_documents: int = 2,
    max_users: int = 1,
    is_revoked: bool = False,
) -> None:
    lic = orm.License(
        id=uuid4(),
        tenant_id=tenant_id,
        license_key=f"key-{uuid4()}",
        plan="standard",
        mode="online_subscription",
        issued_at=datetime.datetime.now(datetime.UTC),
        max_documents=max_documents,
        max_users=max_users,
        is_revoked=is_revoked,
    )
    with sm() as session, session.begin():
        session.add(lic)


def _add_documents(sm: sessionmaker[Session], tenant_id: uuid4, n: int) -> None:  # type: ignore[valid-type]
    with sm() as session, session.begin():
        for _ in range(n):
            doc_hash = uuid4().hex
            session.add(
                orm.Document(
                    id=uuid4(),
                    tenant_id=tenant_id,
                    source_type="s3",
                    source_uri=f"s3://confessa-docs/{tenant_id}/documents/{doc_hash}/f.txt",
                    content_hash=doc_hash,
                    language="ru",
                    access_level=0,
                    status="ready",
                )
            )


@pytest.mark.asyncio
async def test_enforce_quota_documents_under_and_over(sm: sessionmaker[Session]) -> None:
    seeded = _seed_tenant(sm)
    _seed_license(sm, seeded.id, max_documents=2)
    resolver = SqlAlchemyTenantResolver(sm)

    _add_documents(sm, seeded.id, 2)
    # At the cap (2 == 2) is allowed.
    await resolver.enforce_quota(seeded.id, "documents")

    # Exceeding the cap raises.
    _add_documents(sm, seeded.id, 1)
    with pytest.raises(QuotaExceededError) as exc:
        await resolver.enforce_quota(seeded.id, "documents")
    assert exc.value.metric == "documents"
    assert exc.value.limit == 2
    assert exc.value.current == 3


@pytest.mark.asyncio
async def test_enforce_quota_requests_is_noop(sm: sessionmaker[Session]) -> None:
    seeded = _seed_tenant(sm)
    resolver = SqlAlchemyTenantResolver(sm)
    # No license, but requests has no cap -> must not raise.
    await resolver.enforce_quota(seeded.id, "requests")


@pytest.mark.asyncio
async def test_enforce_quota_no_license_is_fail_closed(sm: sessionmaker[Session]) -> None:
    seeded = _seed_tenant(sm)
    resolver = SqlAlchemyTenantResolver(sm)
    _add_documents(sm, seeded.id, 1)
    # No active license => cap is 0 => any usage exceeds.
    with pytest.raises(QuotaExceededError) as exc:
        await resolver.enforce_quota(seeded.id, "documents")
    assert exc.value.limit == 0


@pytest.mark.asyncio
async def test_enforce_quota_revoked_license_fail_closed(sm: sessionmaker[Session]) -> None:
    seeded = _seed_tenant(sm)
    _seed_license(sm, seeded.id, max_documents=100, is_revoked=True)
    resolver = SqlAlchemyTenantResolver(sm)
    _add_documents(sm, seeded.id, 1)
    # Revoked license is ignored => cap is 0 => raises.
    with pytest.raises(QuotaExceededError):
        await resolver.enforce_quota(seeded.id, "documents")


def test_production_composition_root_wires_resolver() -> None:
    """The uvicorn entrypoint ``services.api.widget_app:app`` must wire the DB-backed resolver.

    Guards the deployment fix: without it, on-demand TLS (Caddy ``ask``) and tenant routing
    would resolve no tenant and 404 every host in production.
    """
    from services.api.widget_app import app

    assert isinstance(app.tenant_resolver, SqlAlchemyTenantResolver)


def test_production_composition_root_wires_generation_pipeline() -> None:
    """The uvicorn entrypoint ``services.api.widget_app:app`` must wire a real RAG pipeline.

    Guards against regressing to the mock-response branch in ``_handle_chat_stream``: without a
    ``GenerationPipeline`` the chat stream answers every query with the hardcoded
    "This is the Enterprise RAG response." stub instead of running search + LLM generation.
    """
    from rag_core.generation.pipeline import GenerationPipeline
    from services.api.widget_app import app

    assert isinstance(app.pipeline, GenerationPipeline)

