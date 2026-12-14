"""Total storage quota per tenant: platform ceiling, backoffice override, explanatory 413."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from rag_core.admin.service import AdminService
from rag_core.admin.storage_policy import GB, resolve_storage_policy
from rag_core.backoffice.schema import backoffice_audit_log_table
from rag_core.backoffice.service import BackofficeError, BackofficeService
from rag_core.db.models import Document
from rag_core.ingestion.object_storage import LocalObjectStorage
from services.api.admin_app import AdminAPIApp
from tests.test_admin_upload import _multipart, _post
from tests.test_upload_limits import _settings, _tenant, sm  # noqa: F401


def test_storage_defaults_and_startup_check() -> None:
    from rag_core.contracts.settings import Settings

    s = Settings(_env_file=None)
    assert (s.storage_hard_max_gb, s.storage_default_quota_gb) == (1024, 20)
    with pytest.raises(ValidationError):
        _settings(storage_hard_max_gb=10, storage_default_quota_gb=20)


def test_storage_policy_sources() -> None:
    s = _settings(storage_hard_max_gb=100, storage_default_quota_gb=20)
    assert resolve_storage_policy(s, None).source == "tenant_default"
    p = resolve_storage_policy(s, {"storage_quota_gb": 5}, used_bytes=4 * GB)
    assert (p.quota_gb, p.source, p.used_percent) == (5, "tenant", 80.0)
    assert p.to_dict()["storage_warn"] is True
    assert resolve_storage_policy(s, {"storage_quota_gb": 500}).source == "platform"


@pytest.mark.asyncio
async def test_upload_over_storage_quota(sm: sessionmaker[Session], tmp_path: Path) -> None:  # noqa: F811
    tid = _tenant(sm, {"storage_quota_gb": 1})

    async def enqueue(*_: Any) -> None:
        return None

    service = AdminService(
        session_factory=sm,
        object_storage=LocalObjectStorage(tmp_path / "s"),
        enqueue_ingest=enqueue,
    )
    app = AdminAPIApp(admin_service=service, session_factory=sm, settings=_settings())
    status, _ = await _post(app, _multipart([("a.txt", b"first")]), tid)
    assert status == 201
    with sm() as session, session.begin():  # pretend the tenant has almost filled 1 GB
        session.execute(
            update(Document)
            .where(Document.tenant_id == tid)
            .values(doc_metadata={"file_name": "a.txt", "size_bytes": GB - 3})
        )

    status, payload = await _post(app, _multipart([("b.txt", b"second")]), tid)
    assert status == 413
    assert payload["code"] == "storage_quota_exceeded"
    assert payload["limit_source"] == "tenant"
    assert "superadministrator" in payload["error"]

    # Re-uploading identical content does not consume extra storage.
    status, _ = await _post(app, _multipart([("a.txt", b"first")]), tid)
    assert status == 201


def test_backoffice_storage_quota(sm: sessionmaker[Session]) -> None:  # noqa: F811
    s = _settings(storage_hard_max_gb=100, storage_default_quota_gb=20)
    bo = BackofficeService(session_factory=sm, settings=s)
    tid = _tenant(sm)
    actor = uuid4()
    assert bo.get_tenant_storage(tid)["storage_source"] == "tenant_default"
    res = bo.set_tenant_storage_quota(tid, 50, actor_user_id=actor)
    assert (res["storage_quota_gb"], res["storage_source"]) == (50, "tenant")
    with pytest.raises(BackofficeError, match="platform ceiling 100"):
        bo.set_tenant_storage_quota(tid, 101, actor_user_id=actor)
    res = bo.set_tenant_storage_quota(tid, None, actor_user_id=actor)
    assert res["storage_quota_gb"] == 20
    with sm() as session:
        rows = session.execute(
            select(backoffice_audit_log_table).where(
                backoffice_audit_log_table.c.action == "tenant.storage_quota.update"
            )
        ).all()
    assert [r.payload["new_storage_quota_gb"] for r in rows] == [50, None]
