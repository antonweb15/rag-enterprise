"""Admin file-manager upload: multipart parsing, validation, storage and ingest enqueue."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from rag_core.admin.service import AdminService
from rag_core.contracts.enums import DocumentStatus
from rag_core.db.models import Base, Document
from rag_core.ingestion.object_storage import LocalObjectStorage
from services.api.admin_app import AdminAPIApp, _sanitize_file_name

BOUNDARY = "----testboundary"


def _multipart(files: list[tuple[str, bytes]], access_level: str = "1") -> bytes:
    out = b""
    for name, data in files:
        out += (
            (
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
                f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
            + data
            + b"\r\n"
        )
    out += (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="access_level"\r\n\r\n'
        f"{access_level}\r\n--{BOUNDARY}--\r\n"
    ).encode()
    return out


@pytest.fixture
def env(tmp_path: Path) -> tuple[sessionmaker[Session], LocalObjectStorage, list[tuple[Any, ...]]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    Base.metadata.create_all(engine)
    return sessionmaker(engine), LocalObjectStorage(tmp_path / "store"), []


def _service(env: Any, fail: bool = False) -> AdminService:
    sm, storage, calls = env

    async def enqueue(tenant_id: UUID, ref: str, content_hash: str, level: int) -> None:
        if fail:
            raise RuntimeError("queue down")
        calls.append((tenant_id, ref, content_hash, level))

    return AdminService(session_factory=sm, object_storage=storage, enqueue_ingest=enqueue)


async def _post(app: AdminAPIApp, body: bytes, tenant_id: UUID) -> tuple[int, dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    user = SimpleNamespace(id=uuid4(), email="op@corp")
    headers = {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}
    await app._handle_document_upload(receive, send, headers, tenant_id, user, "127.0.0.1", "ua")  # type: ignore[arg-type]
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    payload = json.loads(next(m["body"] for m in sent if m["type"] == "http.response.body"))
    return status, payload


@pytest.mark.asyncio
async def test_multipart_upload_stores_bytes_and_enqueues(env: Any) -> None:
    service = _service(env)
    app = AdminAPIApp(admin_service=service, session_factory=env[0])
    tenant_id = uuid4()
    data = b"%PDF-1.4 \x00\xff binary"

    status, payload = await _post(app, _multipart([("report.pdf", data)]), tenant_id)

    assert status == 201
    assert payload["file_name"] == "report.pdf"
    assert payload["status"] == "pending"
    keys = await env[1].list(tenant_id)
    assert len(keys) == 1
    assert await env[1].get(tenant_id, keys[0]) == data
    assert len(env[2]) == 1
    assert env[2][0][0] == tenant_id
    assert env[2][0][3] == 1


@pytest.mark.asyncio
async def test_multipart_upload_rejects_bad_files(env: Any) -> None:
    app = AdminAPIApp(admin_service=_service(env), session_factory=env[0])
    body = _multipart([("empty.txt", b""), ("virus.exe", b"MZ")])
    status, payload = await _post(app, body, uuid4())
    assert status == 400
    codes = [r["code"] for r in payload["results"]]
    assert codes == ["empty_file", "unsupported_type"]
    assert env[2] == []


@pytest.mark.asyncio
async def test_partial_success_returns_201_with_per_file_results(env: Any) -> None:
    app = AdminAPIApp(admin_service=_service(env), session_factory=env[0])
    body = _multipart([("ok.md", b"# hi"), ("bad.exe", b"x")])
    status, payload = await _post(app, body, uuid4())
    assert status == 201
    assert [r["status"] for r in payload["results"]] == ["ok", "error"]


@pytest.mark.asyncio
async def test_enqueue_failure_marks_document_failed(env: Any) -> None:
    app = AdminAPIApp(admin_service=_service(env, fail=True), session_factory=env[0])
    status, payload = await _post(app, _multipart([("a.txt", b"hello")]), uuid4())
    assert status == 502
    with env[0]() as session:
        doc = session.query(Document).one()
        assert doc.status == str(DocumentStatus.FAILED)
        assert "queue down" in (doc.error_message or "")


@pytest.mark.asyncio
async def test_reindex_enqueues(env: Any) -> None:
    service = _service(env)
    tenant_id = uuid4()
    doc = await service.upload_document(tenant_id=tenant_id, file_name="a.txt", content=b"x")
    await service.reindex_document(tenant_id=tenant_id, document_id=doc.id)
    assert len(env[2]) == 2
    assert env[2][1][2] == doc.content_hash


def test_sanitize_file_name() -> None:
    assert _sanitize_file_name("../../etc/passwd") == "passwd"
    assert _sanitize_file_name("C:\\x\\y.pdf") == "y.pdf"
    assert _sanitize_file_name("..") == "unnamed.bin"


def test_to_asyncpg_dsn_strips_sqlalchemy_driver() -> None:
    from rag_core.ingestion.tasks import to_asyncpg_dsn

    assert (
        to_asyncpg_dsn("postgresql+psycopg://u:p%40ss@h:5432/db?sslmode=require")
        == "postgresql://u:p%40ss@h:5432/db?sslmode=require"
    )
    assert to_asyncpg_dsn("postgres://u:p@h/db") == "postgresql://u:p@h/db"
