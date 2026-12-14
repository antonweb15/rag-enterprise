"""Upload size policy: platform hard ceiling, per-tenant limit (backoffice) and explanatory 413."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from rag_core.admin.service import AdminService
from rag_core.admin.upload_policy import resolve_upload_policy
from rag_core.backoffice.schema import backoffice_audit_log_table, create_backoffice_schema
from rag_core.backoffice.service import BackofficeError, BackofficeService
from rag_core.contracts.settings import Settings
from rag_core.db.models import Base, Tenant
from rag_core.ingestion.object_storage import LocalObjectStorage
from services.api.admin_app import AdminAPIApp
from tests.test_admin_upload import _multipart, _post


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"jwt_secret": "c" * 48, "backoffice_totp_required": False}
    base.update(kw)
    return Settings(**base)


def test_defaults_are_large_and_consistent() -> None:
    s = Settings(_env_file=None)
    assert s.upload_hard_max_mb == 2048
    assert s.upload_default_max_mb == 500
    assert s.upload_default_max_mb <= s.upload_hard_max_mb


def test_default_above_ceiling_fails_at_startup() -> None:
    with pytest.raises(ValidationError):
        _settings(upload_hard_max_mb=100, upload_default_max_mb=500)


def test_policy_resolution_sources() -> None:
    s = _settings(upload_hard_max_mb=1000, upload_default_max_mb=500)
    p = resolve_upload_policy(s, None)
    assert (p.limit_mb, p.source) == (500, "tenant_default")
    p = resolve_upload_policy(s, {"max_upload_mb": 50})
    assert (p.limit_mb, p.source) == (50, "tenant")
    p = resolve_upload_policy(s, {"max_upload_mb": 5000})
    assert (p.limit_mb, p.source) == (1000, "platform")
    p = resolve_upload_policy(s, {"max_upload_mb": "garbage"})
    assert p.source == "tenant_default"
    assert (
        "superadministrator"
        in resolve_upload_policy(s, {"max_upload_mb": 50}).to_dict()["limit_description"]
    )


@pytest.fixture
def sm(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_engine(f"sqlite:///{tmp_path / 'u.db'}")
    Base.metadata.create_all(engine)
    create_backoffice_schema(engine)
    return sessionmaker(bind=engine, class_=Session, expire_on_commit=False)


def _tenant(sm: sessionmaker[Session], config: dict[str, Any] | None = None) -> UUID:
    tid = uuid4()
    with sm() as session, session.begin():
        session.add(Tenant(id=tid, slug=f"t-{tid.hex[:8]}", name="Acme", config=config or {}))
    return tid


@pytest.mark.asyncio
async def test_upload_over_tenant_limit_explains_who_limited(
    sm: sessionmaker[Session], tmp_path: Path
) -> None:
    tid = _tenant(sm, {"max_upload_mb": 1})

    async def enqueue(*_: Any) -> None:
        return None

    service = AdminService(
        session_factory=sm,
        object_storage=LocalObjectStorage(tmp_path / "s"),
        enqueue_ingest=enqueue,
    )
    app = AdminAPIApp(admin_service=service, session_factory=sm, settings=_settings())
    big = b"x" * (1024 * 1024 + 10)
    status, payload = await _post(app, _multipart([("big.txt", big)]), tid)
    assert status == 413
    assert payload["code"] == "file_too_large"
    assert payload["limit_source"] == "tenant"
    assert payload["limit_mb"] == 1
    assert "superadministrator" in payload["error"]

    status, _ = await _post(app, _multipart([("ok.txt", b"hello")]), tid)
    assert status == 201


def test_backoffice_sets_resets_and_audits_limit(sm: sessionmaker[Session]) -> None:
    s = _settings(upload_hard_max_mb=1000, upload_default_max_mb=300)
    bo = BackofficeService(session_factory=sm, settings=s)
    tid = _tenant(sm)
    actor = uuid4()

    assert bo.get_tenant_upload_limit(tid)["limit_source"] == "tenant_default"
    res = bo.set_tenant_upload_limit(tid, 800, actor_user_id=actor, actor_email="root@v")
    assert (res["limit_mb"], res["limit_source"]) == (800, "tenant")
    with pytest.raises(BackofficeError, match="platform ceiling 1000"):
        bo.set_tenant_upload_limit(tid, 1001, actor_user_id=actor)
    res = bo.set_tenant_upload_limit(tid, None, actor_user_id=actor)
    assert (res["limit_mb"], res["limit_source"]) == (300, "tenant_default")

    with sm() as session:
        rows = session.execute(
            select(backoffice_audit_log_table).where(
                backoffice_audit_log_table.c.action == "tenant.upload_limit.update"
            )
        ).all()
    assert [r.payload["new_max_upload_mb"] for r in rows] == [800, None]
    assert rows[1].payload["old_max_upload_mb"] == 800
