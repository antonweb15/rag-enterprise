"""Admin API application (`services/api/admin_app.py`).

Canonical specification - `core/admin_panel.md` §3, §4, §5, §5A, §10, `core/eval_and_ops.md` §3.5.
Private operator contour running on 127.0.0.1:8001 / 8080.

Features:
- fastapi-users / CookieTransport auth (HS256 per-install secret, HttpOnly + Secure).
- Double-submit CSRF protection (X-CSRF-Token header on unsafe HTTP methods).
- Mandatory TOTP 2FA for AdminRole.ADMIN and optional for other roles.
- Role-based Access Control (RBAC: Admin > Operator > Viewer).
- Private rate limiting per authenticated user / IP (`admin_rate_limit_per_minute`).
- Live ingest statuses over SSE (`LISTEN/NOTIFY` fallback polling).
- Static SPA file serving for Box deployment mode with path traversal protection.
- Complete AdminUser management endpoints and audit logging with IP/UA.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID, uuid4

from sqlalchemy import select

from rag_core.admin.auth import (
    AuthError,
    CSRFError,
    RBACPermissionDeniedError,
    create_admin_session_jwt,
    enforce_role,
    generate_csrf_token,
    verify_admin_session_jwt,
    verify_password,
    verify_totp_code,
)
from rag_core.admin.service import AdminService
from rag_core.admin.storage_policy import (
    StoragePolicy,
    load_storage_policy,
    storage_quota_error,
)
from rag_core.admin.upload_policy import (
    ALLOWED_UPLOAD_EXTENSIONS,
    MB,
    UploadPolicy,
    file_too_large_error,
    resolve_upload_policy,
)
from rag_core.channels.rate_limit import InMemoryRateLimiter
from rag_core.contracts.enums import (
    AccessLevel,
    AdminRole,
    DocumentStatus,
)
from rag_core.contracts.interfaces import BaseObjectStorage
from rag_core.contracts.models import (
    AdminLoginRequest,
    AdminLoginResponse,
    AdminUserCreate,
    AdminUserRead,
    AdminUserUpdate,
    CollectionCreateRequest,
    DocumentAclCreateRequest,
    DocumentReclassifyRequest,
    GroupCreateRequest,
    GroupMemberAddRequest,
    LicenseActivationRequest,
    PlaygroundRetrieveRequest,
    TwoFactorVerifyRequest,
    UserCreateRequest,
    UserUpdateRequest,
    WidgetAddressingSettings,
)
from rag_core.contracts.settings import Settings
from rag_core.db import models as orm
from rag_core.db.session import SessionFactory, build_session_factory
from rag_core.ingestion.object_storage import build_object_storage
from rag_core.tenancy.resolver import normalize_slug

logger = logging.getLogger(__name__)


def _sanitize_file_name(name: str) -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ch.isprintable()).strip().strip(".")
    return base[:200] or "unnamed.bin"


def _upload_err(file_name: str, http_status: int, code: str, message: str) -> dict[str, Any]:
    return {
        "file_name": file_name,
        "status": "error",
        "http_status": http_status,
        "code": code,
        "error": message,
    }


def _extract_boundary(content_type: str) -> str | None:
    """Extracts the ``boundary`` parameter from a multipart Content-Type header."""
    for param in content_type.split(";")[1:]:
        param = param.strip()
        if param.lower().startswith("boundary="):
            value = param[len("boundary=") :].strip()
            if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
                value = value[1:-1]
            return value
    return None


def _parse_multipart(raw: bytes, boundary: str) -> tuple[list[tuple[str, bytes, str]], str | None]:
    """Parses a multipart/form-data body by slicing the raw bytes (single pass).

    The previous ``email.BytesParser`` path materialised a whole message tree and base64-decoded
    every part, which for a 90 MB PDF meant several extra in-memory copies of the payload. This
    splitter keeps peak memory close to one copy; the browser guarantees the boundary string does
    not occur inside a part.
    """
    delimiter = b"--" + boundary.encode("latin-1")
    files: list[tuple[str, bytes, str]] = []
    access: str | None = None
    for chunk in raw.split(delimiter):
        # First chunk is the (usually empty) preamble; last chunk is the closing "--".
        if not chunk or chunk.startswith(b"--"):
            continue
        # Remove exactly one framing CRLF on each side (the delimiter's own CRLFs), never the
        # file's trailing bytes.
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        headers_blob, sep, body = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue

        name: str | None = None
        filename: str | None = None
        part_type = "application/octet-stream"
        for line in headers_blob.split(b"\r\n"):
            if b":" not in line:
                continue
            key, value = line.split(b":", 1)
            key = key.strip().lower()
            value = value.strip()
            if key == b"content-disposition":
                for token in value.decode("latin-1").split(";"):
                    token = token.strip()
                    if token.lower().startswith("name="):
                        name = token[5:].strip().strip('"')
                    elif token.lower().startswith("filename="):
                        filename = token[9:].strip().strip('"')
            elif key == b"content-type":
                part_type = value.decode("latin-1")

        if filename is not None:
            files.append((filename, body, part_type))
        elif name == "access_level":
            access = body.decode("utf-8").strip()
    return files, access


def _parse_upload(raw: bytes, content_type: str) -> tuple[list[tuple[str, bytes, str]], str | None]:
    """Returns ``([(file_name, content, mime)], access_level)`` from multipart or JSON bodies."""
    if content_type.lower().startswith("multipart/form-data"):
        boundary = _extract_boundary(content_type)
        if not boundary:
            raise ValueError("Malformed multipart body: missing boundary")
        return _parse_multipart(raw, boundary)
    body = json.loads(raw.decode("utf-8")) if raw else {}
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object")
    content_b64 = body.get("content_b64") or ""
    content = base64.b64decode(content_b64, validate=True) if content_b64 else b""
    file_name = str(body.get("file_name") or "unnamed.bin")
    files = [(file_name, content, str(body.get("mime_type") or ""))]
    access_val = body.get("access_level")
    return files, None if access_val is None else str(access_val)


def _parse_cookies(cookie_header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    if not cookie_header:
        return cookies
    for item in cookie_header.split(";"):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


class AdminAPIApp:
    """Private ASGI 3.0 Application for the Admin contour."""

    def __init__(
        self,
        settings: Settings | None = None,
        admin_service: AdminService | None = None,
        session_factory: SessionFactory | None = None,
        object_storage: BaseObjectStorage | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.session_factory = session_factory or build_session_factory(self.settings.postgres_dsn)
        enqueuer = None
        if self.settings.postgres_dsn.startswith("postgres"):
            from rag_core.ingestion.tasks import build_task_enqueuer

            enqueuer = build_task_enqueuer(self.settings.postgres_dsn)
        self.service = admin_service or AdminService(
            session_factory=self.session_factory,
            object_storage=object_storage or build_object_storage(self.settings),
            settings=self.settings,
            enqueue_ingest=enqueuer,
        )
        self.rate_limiter = InMemoryRateLimiter(
            max_requests_per_minute=self.settings.admin_rate_limit_per_minute
        )

        secret = self.settings.jwt_secret
        if not secret or len(secret) < 32:
            secret = secrets.token_hex(32)
        self.jwt_secret = secret

        # Bounded CSRF token store (max 10k sessions, session_token -> csrf_token)
        self._csrf_store: dict[str, str] = {}

    def _get_client_ip(self, scope: dict[str, Any], headers: dict[str, str]) -> str:
        # For security: socket client IP by default, unless explicitly trusted proxy configured
        client = scope.get("client")
        if client and isinstance(client, (list, tuple)) and client[0]:
            return str(client[0])
        forwarded = headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return "127.0.0.1"

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
    ) -> None:
        if scope["type"] != "http":
            return

        method = scope["method"].upper()
        path = scope["path"]
        raw_headers = dict(scope.get("headers", []))
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in raw_headers.items()}
        client_ip = self._get_client_ip(scope, headers)
        user_agent = headers.get("user-agent")

        # Rate limiting check (exclude static assets and health)
        if not path.startswith("/assets/") and path not in ("/favicon.ico", "/api/v1/admin/config"):
            cookies = _parse_cookies(headers.get("cookie", ""))
            session_token = cookies.get(self.settings.session_cookie_name)
            rate_key = f"token:{session_token[:16]}" if session_token else f"ip:{client_ip}"
            allowed = await self.rate_limiter.is_allowed(rate_key)
            if not allowed:
                await self._send_json(
                    send,
                    {"error": "Too Many Requests", "message": "Admin rate limit exceeded"},
                    status=429,
                )
                return

        started = time.perf_counter()
        try:
            await self._route_request(
                scope, receive, send, method, path, headers, client_ip, user_agent
            )
        except AuthError as exc:
            await self._send_json(
                send, {"error": "Unauthorized", "message": exc.message}, status=exc.status_code
            )
        except RBACPermissionDeniedError as exc:
            await self._send_json(send, {"error": "Forbidden", "message": exc.message}, status=403)
        except ValueError as exc:
            await self._send_json(send, {"error": "Bad Request", "message": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Unhandled error in AdminAPIApp: %s", exc)
            await self._send_json(
                send,
                {"error": "Internal Server Error", "message": str(exc)},
                status=500,
            )
        finally:
            if path.startswith("/api/"):
                elapsed_ms = (time.perf_counter() - started) * 1000
                log = logger.warning if elapsed_ms > 1000 else logger.info
                log("admin-api %s %s %.0fms", method, path, elapsed_ms)

    # -------------------------------------------------------------------------
    # Authentication & Session verification (§4, fail-closed)
    # -------------------------------------------------------------------------
    async def _authenticate_request(
        self,
        headers: dict[str, str],
        required_role: AdminRole | None = None,
        require_mfa: bool = True,
    ) -> tuple[AdminUserRead, str]:
        cookies = _parse_cookies(headers.get("cookie", ""))
        session_token = cookies.get(self.settings.session_cookie_name)
        if not session_token:
            raise AuthError("Missing session cookie", status_code=401)

        payload = verify_admin_session_jwt(session_token, secret=self.jwt_secret)
        if require_mfa and payload.get("mfa") is False:
            raise AuthError(
                "2FA enrollment required before accessing admin functions", status_code=403
            )

        user_id_str = payload.get("sub")
        if not user_id_str:
            raise AuthError("Malformed session token", status_code=401)

        try:
            user_id = UUID(user_id_str)
        except ValueError as exc:
            raise AuthError("Invalid user ID in session", status_code=401) from exc

        # Strict DB lookup (fail-closed, never synthesize superuser)
        user = await asyncio.to_thread(self.service.get_admin_user_sync, user_id)
        if user is None:
            raise AuthError("Admin user no longer exists or was deleted", status_code=401)
        if not user.is_active:
            raise AuthError("Admin account is deactivated", status_code=403)

        if required_role is not None:
            enforce_role(user, required_role)

        return user, session_token

    def _verify_csrf(self, method: str, headers: dict[str, str], session_token: str) -> None:
        """Enforces double-submit CSRF for state-changing HTTP methods."""
        if method in ("GET", "HEAD", "OPTIONS"):
            return

        header_csrf = headers.get("x-csrf-token")
        if not header_csrf:
            raise CSRFError("Missing X-CSRF-Token header")

        session_csrf = self._csrf_store.get(session_token)
        if not session_csrf or not hmac.compare_digest(header_csrf, session_csrf):
            raise CSRFError("Invalid CSRF token")

    def _maybe_rotate_session_token(self, token: str, user: AdminUserRead) -> str:
        """Re-issues the session JWT once more than half of its TTL has elapsed (rolling session).

        The CSRF token bound to the old session is carried over to the new one.
        """
        try:
            payload = verify_admin_session_jwt(token, secret=self.jwt_secret)
        except AuthError:
            return token
        ttl = self.settings.session_ttl_seconds
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)) or exp - time.time() > ttl / 2:
            return token
        new_token = create_admin_session_jwt(
            user_id=user.id,
            email=user.email,
            role=user.role,
            tenant_id=user.tenant_id,
            secret=self.jwt_secret,
            ttl_seconds=ttl,
            mfa_verified=payload.get("mfa") is not False,
        )
        old_csrf = self._csrf_store.pop(token, None)
        if old_csrf:
            self._csrf_store[new_token] = old_csrf
        return new_token

    def _build_session_cookie(self, token: str) -> str:
        """Builds the Set-Cookie value for the admin session JWT.

        Centralised so login and the rolling-session refresh (/auth/me) always emit identical
        cookie attributes (Path/Max-Age/HttpOnly/SameSite/Domain/Secure).
        """
        cookie_val = (
            f"{self.settings.session_cookie_name}={token}; "
            f"Path=/api/v1; "
            f"Max-Age={self.settings.session_ttl_seconds}; "
            f"HttpOnly; "
            f"SameSite={self.settings.session_cookie_samesite.capitalize()}"
        )
        if self.settings.session_cookie_domain:
            cookie_val += f"; Domain={self.settings.session_cookie_domain}"
        if self.settings.session_cookie_secure:
            cookie_val += "; Secure"
        return cookie_val

    def _ensure_csrf_token(self, session_token: str) -> str:
        """Returns the CSRF token bound to a session, re-issuing it if missing.

        The CSRF store is in-memory and is wiped on every process restart/redeploy; without this
        re-issue a still-valid session cookie would keep failing CSRF on state-changing requests.
        """
        csrf_token = self._csrf_store.get(session_token)
        if not csrf_token:
            csrf_token = generate_csrf_token()
            if len(self._csrf_store) > 10000:
                self._csrf_store.clear()
            self._csrf_store[session_token] = csrf_token
        return csrf_token

    # -------------------------------------------------------------------------
    # Routing dispatcher
    # -------------------------------------------------------------------------
    async def _route_request(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
        method: str,
        path: str,
        headers: dict[str, str],
        client_ip: str,
        user_agent: str | None,
    ) -> None:
        # Public runtime config (§3)
        if method == "GET" and path == "/api/v1/admin/config":
            config = await self.service.get_config()
            await self._send_json(send, config.model_dump(mode="json"))
            return

        # Auth endpoints (§4)
        if method == "POST" and path == "/api/v1/admin/auth/login":
            await self._handle_login(receive, send, headers, client_ip, user_agent)
            return

        if method == "POST" and path == "/api/v1/admin/auth/logout":
            await self._handle_logout(send, headers, client_ip, user_agent)
            return

        if method == "GET" and path == "/api/v1/admin/auth/me":
            user, token = await self._authenticate_request(headers, require_mfa=False)
            # SPA expects {user, csrf_token}; also re-issue CSRF (lost on restart) and refresh the
            # cookie Max-Age so active usage keeps the session alive (rolling session).
            token = self._maybe_rotate_session_token(token, user)
            csrf_token = self._ensure_csrf_token(token)
            cookie_header = self._build_session_cookie(token)
            mfa_required = (
                user.role == AdminRole.ADMIN
                and self.settings.totp_required_for_admin
                and not user.totp_enabled
            )
            await self._send_json(
                send,
                {
                    "user": user.model_dump(mode="json"),
                    "csrf_token": csrf_token,
                    "mfa_required": mfa_required,
                },
                headers=[(b"set-cookie", cookie_header.encode("ascii"))],
            )
            return

        if method == "POST" and path == "/api/v1/admin/auth/2fa/setup":
            user, token = await self._authenticate_request(headers, require_mfa=False)
            self._verify_csrf(method, headers, token)
            setup_res = self.service.setup_admin_totp_sync(
                user.id,
                ip_address=client_ip,
                user_agent=user_agent,
                actor_user_id=user.id,
                actor_email=user.email,
            )
            await self._send_json(send, setup_res.model_dump(mode="json"))
            return

        if method == "POST" and path == "/api/v1/admin/auth/2fa/verify":
            user, token = await self._authenticate_request(headers, require_mfa=False)
            self._verify_csrf(method, headers, token)
            body = await self._read_json(receive)
            req = TwoFactorVerifyRequest.model_validate(body)
            success = self.service.verify_admin_totp_sync(
                user.id,
                code=req.code,
                ip_address=client_ip,
                user_agent=user_agent,
                actor_user_id=user.id,
                actor_email=user.email,
            )
            if not success:
                raise ValueError("Invalid 2FA verification code")
            await self._send_json(send, {"status": "ok", "message": "2FA successfully enabled"})
            return

        if method == "POST" and path == "/api/v1/admin/auth/2fa/disable":
            user, token = await self._authenticate_request(headers, require_mfa=False)
            self._verify_csrf(method, headers, token)
            self.service.disable_admin_totp_sync(
                user.id,
                ip_address=client_ip,
                user_agent=user_agent,
                actor_user_id=user.id,
                actor_email=user.email,
            )
            await self._send_json(send, {"status": "ok", "message": "2FA disabled"})
            return

        # Widget addressing settings (admin panel "Widget" section) - ADMIN role required.
        if path == "/api/v1/admin/widget-settings":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            if method == "GET":
                current = self._get_widget_settings(user.tenant_id)
                payload = self._widget_settings_payload(user.tenant_id, current)
                await self._send_json(send, payload)
                return
            if method in ("PUT", "POST"):
                self._verify_csrf(method, headers, token)
                body = await self._read_json(receive)
                req_ws = WidgetAddressingSettings.model_validate(body)
                saved = self._update_widget_settings(user.tenant_id, req_ws)
                # Echo the read-only slug/page_url/snippet_code too, so the admin UI keeps
                # the snippet and page link visible after a save without a second GET.
                payload = self._widget_settings_payload(user.tenant_id, saved)
                await self._send_json(send, payload)
                return

        # Admin Users CRUD (§4, §13) - ADMIN role required
        if path == "/api/v1/admin/admin-users":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            if method == "GET":
                query_params = parse_qs(scope.get("query_string", b"").decode("utf-8"))
                page = int(query_params.get("page", ["1"])[0])
                per_page = int(query_params.get("per_page", ["50"])[0])
                page_res = self.service.list_admin_users_sync(
                    tenant_id=user.tenant_id, page=page, per_page=per_page
                )
                await self._send_json(send, page_res.model_dump(mode="json"))
                return
            elif method == "POST":
                body = await self._read_json(receive)
                req_admin = AdminUserCreate.model_validate(body)
                created = self.service.create_admin_user_sync(
                    email=req_admin.email,
                    password=req_admin.password,
                    role=req_admin.role,
                    tenant_id=user.tenant_id,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    actor_user_id=user.id,
                    actor_email=user.email,
                )
                await self._send_json(send, created.model_dump(mode="json"), status=201)
                return

        m_admin_user = re.match(r"^/api/v1/admin/admin-users/([0-9a-fA-F-]+)$", path)
        if m_admin_user:
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            target_admin_id = UUID(m_admin_user.group(1))
            if method == "GET":
                target_user = self.service.get_admin_user_sync(target_admin_id)
                if not target_user:
                    await self._send_json(send, {"error": "Admin user not found"}, status=404)
                    return
                await self._send_json(send, target_user.model_dump(mode="json"))
                return
            elif method == "PATCH":
                body = await self._read_json(receive)
                req_up = AdminUserUpdate.model_validate(body)
                updated = self.service.update_admin_user_sync(
                    user_id=target_admin_id,
                    role=req_up.role,
                    is_active=req_up.is_active,
                    password=req_up.password,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    actor_user_id=user.id,
                    actor_email=user.email,
                )
                await self._send_json(send, updated.model_dump(mode="json"))
                return
            elif method == "DELETE":
                self.service.delete_admin_user_sync(
                    user_id=target_admin_id,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    actor_user_id=user.id,
                    actor_email=user.email,
                )
                await self._send_json(
                    send, {"status": "ok", "message": "Admin user deleted"}, status=200
                )
                return

        # Dashboard & Queue endpoints (§9) - VIEWER role minimum
        if method == "GET" and path == "/api/v1/admin/dashboard":
            user, _ = await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
            tenant_id = self._resolve_tenant(user)
            stats = await self.service.get_dashboard_stats(tenant_id)
            await self._send_json(send, stats.model_dump(mode="json"))
            return

        if method == "GET" and path == "/api/v1/admin/queue":
            user, _ = await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
            tenant_id = self._resolve_tenant(user)
            query_params = parse_qs(scope.get("query_string", b"").decode("utf-8"))
            state_str = query_params.get("state", [None])[0]
            state = DocumentStatus(state_str) if state_str else None
            queue_items = await self.service.get_ingest_queue(tenant_id, state=state)
            await self._send_json(send, [i.model_dump(mode="json") for i in queue_items])
            return

        if method == "GET" and path == "/api/v1/admin/events/ingest":
            user, _ = await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
            tenant_id = self._resolve_tenant(user)
            await self._handle_sse_stream(send, tenant_id, receive)
            return

        # License management (§6, §8)
        if method == "GET" and path == "/api/v1/admin/license":
            user, _ = await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
            tenant_id = self._resolve_tenant(user)
            status = await self.service.get_license_status(tenant_id)
            await self._send_json(send, status.model_dump(mode="json"))
            return

        if method == "POST" and path == "/api/v1/admin/license/activate":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            body = await self._read_json(receive)
            req_lic = LicenseActivationRequest.model_validate(body)
            tenant_id = self._resolve_tenant(user)
            new_status = await self.service.activate_license(
                tenant_id,
                req_lic,
                actor_user_id=user.id,
                actor_email=user.email,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            await self._send_json(send, new_status.model_dump(mode="json"))
            return

        if method == "GET" and path == "/api/v1/admin/license/fingerprint":
            await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
            fp = self.service.get_machine_fingerprint()
            await self._send_json(send, fp.model_dump(mode="json"))
            return

        # Documents CRUD (§5, §7)
        if method == "GET" and path == "/api/v1/admin/upload-policy":
            user, _ = await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
            policy = await asyncio.to_thread(self._upload_policy, user.tenant_id)
            data = policy.to_dict()
            if user.tenant_id is not None:
                storage = await asyncio.to_thread(self._storage_policy, user.tenant_id)
                data.update(storage.to_dict())
            await self._send_json(send, data)
            return

        # Documented alias (core/admin_panel.md) used by the admin SPA.
        if path == "/api/v1/admin/documents/upload" and method == "POST":
            user, token = await self._authenticate_request(
                headers, required_role=AdminRole.OPERATOR
            )
            self._verify_csrf(method, headers, token)
            tenant_id = self._resolve_tenant(user)
            await self._handle_document_upload(
                receive, send, headers, tenant_id, user, client_ip, user_agent
            )
            return

        if path == "/api/v1/admin/documents":
            if method == "GET":
                user, _ = await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
                tenant_id = self._resolve_tenant(user)
                query_params = parse_qs(scope.get("query_string", b"").decode("utf-8"))
                page = int(query_params.get("page", ["1"])[0])
                per_page = int(query_params.get("per_page", ["20"])[0])
                status_str = query_params.get("status", [None])[0]
                status_filter = DocumentStatus(status_str) if status_str else None
                level_str = query_params.get("access_level", [None])[0]
                level_filter = AccessLevel(int(level_str)) if level_str is not None else None

                docs_page = await self.service.list_documents(
                    tenant_id=tenant_id,
                    page=page,
                    per_page=per_page,
                    status=status_filter,
                    access_level=level_filter,
                )
                await self._send_json(send, docs_page.model_dump(mode="json"))
                return

            if method == "POST":
                user, token = await self._authenticate_request(
                    headers, required_role=AdminRole.OPERATOR
                )
                self._verify_csrf(method, headers, token)
                tenant_id = self._resolve_tenant(user)
                await self._handle_document_upload(
                    receive, send, headers, tenant_id, user, client_ip, user_agent
                )
                return

        m_doc = re.match(r"^/api/v1/admin/documents/([0-9a-fA-F-]+)$", path)
        if m_doc:
            doc_id = UUID(m_doc.group(1))
            if method == "DELETE":
                user, token = await self._authenticate_request(
                    headers, required_role=AdminRole.ADMIN
                )
                self._verify_csrf(method, headers, token)
                tenant_id = self._resolve_tenant(user)
                await self.service.delete_document(
                    tenant_id,
                    doc_id,
                    actor_user_id=user.id,
                    actor_email=user.email,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
                await self._send_json(send, {"status": "ok", "message": "Document deleted"})
                return

        m_reindex = re.match(r"^/api/v1/admin/documents/([0-9a-fA-F-]+)/reindex$", path)
        if m_reindex and method == "POST":
            user, token = await self._authenticate_request(
                headers, required_role=AdminRole.OPERATOR
            )
            self._verify_csrf(method, headers, token)
            doc_id = UUID(m_reindex.group(1))
            tenant_id = self._resolve_tenant(user)
            await self.service.reindex_document(
                tenant_id,
                doc_id,
                actor_user_id=user.id,
                actor_email=user.email,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            await self._send_json(send, {"status": "ok", "message": "Reindex scheduled"})
            return

        m_reclassify = re.match(r"^/api/v1/admin/documents/([0-9a-fA-F-]+)/reclassify$", path)
        if m_reclassify and method == "POST":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            doc_id = UUID(m_reclassify.group(1))
            tenant_id = self._resolve_tenant(user)
            body = await self._read_json(receive)
            req_rec = DocumentReclassifyRequest.model_validate(body)
            await self.service.reclassify_document(
                tenant_id=tenant_id,
                document_id=doc_id,
                new_access_level=req_rec.access_level,
                actor_user_id=user.id,
                actor_email=user.email,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            await self._send_json(send, {"status": "ok", "message": "Document reclassified"})
            return

        m_chunks = re.match(r"^/api/v1/admin/documents/([0-9a-fA-F-]+)/chunks$", path)
        if m_chunks and method == "GET":
            user, _ = await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
            doc_id = UUID(m_chunks.group(1))
            tenant_id = self._resolve_tenant(user)
            query_params = parse_qs(scope.get("query_string", b"").decode("utf-8"))
            include_vec = query_params.get("include_vectors", ["false"])[0].lower() == "true"
            chunk_id_str = query_params.get("chunk_id", [None])[0]
            single_chunk_id = UUID(chunk_id_str) if chunk_id_str else None

            chunks = await self.service.get_document_chunks(
                tenant_id=tenant_id,
                document_id=doc_id,
                include_vectors=include_vec,
                single_chunk_id=single_chunk_id,
            )
            await self._send_json(send, [c.model_dump(mode="json") for c in chunks])
            return

        # Audit Log (§10) - ADMIN role required
        if method == "GET" and path == "/api/v1/admin/audit":
            user, _ = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            tenant_id = self._resolve_tenant(user)
            query_params = parse_qs(scope.get("query_string", b"").decode("utf-8"))
            page = int(query_params.get("page", ["1"])[0])
            per_page = int(query_params.get("per_page", ["50"])[0])
            action = query_params.get("action", [None])[0]
            actor = query_params.get("actor_email", [None])[0]

            audit_page = await self.service.get_audit_log(
                tenant_id=tenant_id,
                page=page,
                per_page=per_page,
                action=action,
                actor_email=actor,
            )
            await self._send_json(send, audit_page.model_dump(mode="json"))
            return

        # Diagnostics / Playground (§9)
        if method == "POST" and path == "/api/v1/admin/playground/retrieve":
            user, _ = await self._authenticate_request(headers, required_role=AdminRole.VIEWER)
            tenant_id = self._resolve_tenant(user)
            body = await self._read_json(receive)
            req_play = PlaygroundRetrieveRequest.model_validate(body)
            play_res = await self.service.playground_retrieve(
                tenant_id=tenant_id,
                query=req_play.query,
                access_level=req_play.access_level,
            )
            await self._send_json(send, play_res.model_dump(mode="json"))
            return

        # Access Control §5A: Users / Groups / Collections / ACL (ADMIN only)
        if path == "/api/v1/admin/users":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            tenant_id = self._resolve_tenant(user)
            if method == "GET":
                query_params = parse_qs(scope.get("query_string", b"").decode("utf-8"))
                page = int(query_params.get("page", ["1"])[0])
                per_page = int(query_params.get("per_page", ["50"])[0])
                users_page = await self.service.list_users(
                    tenant_id=tenant_id, page=page, per_page=per_page
                )
                await self._send_json(send, users_page.model_dump(mode="json"))
                return
            if method == "POST":
                self._verify_csrf(method, headers, token)
                body = await self._read_json(receive)
                req_u = UserCreateRequest.model_validate(body)
                created_u = await self.service.create_user(
                    tenant_id=tenant_id,
                    channel_user_id=req_u.channel_user_id,
                    channel=req_u.channel,
                    access_level=req_u.access_level,
                    is_active=req_u.is_active,
                    user_metadata=req_u.user_metadata,
                    actor_user_id=user.id,
                    actor_email=user.email,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
                await self._send_json(send, created_u.model_dump(mode="json"), status=201)
                return

        m_user = re.match(r"^/api/v1/admin/users/([0-9a-fA-F-]+)$", path)
        if m_user:
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            target_uid = UUID(m_user.group(1))
            tenant_id = self._resolve_tenant(user)
            if method == "PATCH":
                body = await self._read_json(receive)
                req_up_u = UserUpdateRequest.model_validate(body)
                up_u = await self.service.update_user(
                    tenant_id=tenant_id,
                    user_id=target_uid,
                    access_level=req_up_u.access_level,
                    is_active=req_up_u.is_active,
                    actor_user_id=user.id,
                    actor_email=user.email,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
                await self._send_json(send, up_u.model_dump(mode="json"))
                return
            if method == "DELETE":
                await self.service.delete_user(
                    tenant_id=tenant_id,
                    user_id=target_uid,
                    actor_user_id=user.id,
                    actor_email=user.email,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
                await self._send_json(send, {"status": "ok", "message": "User deleted"})
                return

        # Groups CRUD
        if path == "/api/v1/admin/groups":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            tenant_id = self._resolve_tenant(user)
            if method == "GET":
                query_params = parse_qs(scope.get("query_string", b"").decode("utf-8"))
                page = int(query_params.get("page", ["1"])[0])
                per_page = int(query_params.get("per_page", ["50"])[0])
                grp_page = await self.service.list_groups(tenant_id, page=page, per_page=per_page)
                await self._send_json(send, grp_page.model_dump(mode="json"))
                return
            if method == "POST":
                self._verify_csrf(method, headers, token)
                body = await self._read_json(receive)
                req_g = GroupCreateRequest.model_validate(body)
                created_g = await self.service.create_group(
                    tenant_id=tenant_id,
                    name=req_g.name,
                    access_level=req_g.access_level,
                    external_ref=req_g.external_ref,
                    actor_user_id=user.id,
                    actor_email=user.email,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
                await self._send_json(send, created_g.model_dump(mode="json"), status=201)
                return

        m_grp = re.match(r"^/api/v1/admin/groups/([0-9a-fA-F-]+)$", path)
        if m_grp and method == "DELETE":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            grp_id = UUID(m_grp.group(1))
            tenant_id = self._resolve_tenant(user)
            await self.service.delete_group(
                tenant_id,
                grp_id,
                actor_user_id=user.id,
                actor_email=user.email,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            await self._send_json(send, {"status": "ok", "message": "Group deleted"})
            return

        m_grp_mem = re.match(r"^/api/v1/admin/groups/([0-9a-fA-F-]+)/members$", path)
        if m_grp_mem and method == "POST":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            grp_id = UUID(m_grp_mem.group(1))
            tenant_id = self._resolve_tenant(user)
            body = await self._read_json(receive)
            req_mem = GroupMemberAddRequest.model_validate(body)
            await self.service.add_group_member(
                tenant_id,
                grp_id,
                req_mem.user_id,
                actor_user_id=user.id,
                actor_email=user.email,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            await self._send_json(send, {"status": "ok", "message": "Member added to group"})
            return

        m_grp_mem_del = re.match(
            r"^/api/v1/admin/groups/([0-9a-fA-F-]+)/members/([0-9a-fA-F-]+)$", path
        )
        if m_grp_mem_del and method == "DELETE":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            grp_id = UUID(m_grp_mem_del.group(1))
            member_user_id = UUID(m_grp_mem_del.group(2))
            tenant_id = self._resolve_tenant(user)
            await self.service.remove_group_member(
                tenant_id,
                grp_id,
                member_user_id,
                actor_user_id=user.id,
                actor_email=user.email,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            await self._send_json(send, {"status": "ok", "message": "Member removed from group"})
            return

        # Collections CRUD
        if path == "/api/v1/admin/collections":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            tenant_id = self._resolve_tenant(user)
            if method == "GET":
                query_params = parse_qs(scope.get("query_string", b"").decode("utf-8"))
                page = int(query_params.get("page", ["1"])[0])
                per_page = int(query_params.get("per_page", ["50"])[0])
                col_page = await self.service.list_collections(
                    tenant_id, page=page, per_page=per_page
                )
                await self._send_json(send, col_page.model_dump(mode="json"))
                return
            if method == "POST":
                self._verify_csrf(method, headers, token)
                body = await self._read_json(receive)
                req_c = CollectionCreateRequest.model_validate(body)
                created_c = await self.service.create_collection(
                    tenant_id=tenant_id,
                    name=req_c.name,
                    access_level=req_c.access_level,
                    parent_id=req_c.parent_id,
                    actor_user_id=user.id,
                    actor_email=user.email,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
                await self._send_json(send, created_c.model_dump(mode="json"), status=201)
                return

        m_col = re.match(r"^/api/v1/admin/collections/([0-9a-fA-F-]+)$", path)
        if m_col and method == "DELETE":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            col_id = UUID(m_col.group(1))
            tenant_id = self._resolve_tenant(user)
            await self.service.delete_collection(
                tenant_id,
                col_id,
                actor_user_id=user.id,
                actor_email=user.email,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            await self._send_json(send, {"status": "ok", "message": "Collection deleted"})
            return

        # Document ACL
        m_doc_acl = re.match(r"^/api/v1/admin/documents/([0-9a-fA-F-]+)/acl$", path)
        if m_doc_acl and method == "POST":
            user, token = await self._authenticate_request(headers, required_role=AdminRole.ADMIN)
            self._verify_csrf(method, headers, token)
            doc_id = UUID(m_doc_acl.group(1))
            tenant_id = self._resolve_tenant(user)
            body = await self._read_json(receive)
            req_acl = DocumentAclCreateRequest.model_validate(body)
            await self.service.grant_document_acl(
                tenant_id=tenant_id,
                document_id=doc_id,
                principal_type=req_acl.principal_type,
                principal_id=req_acl.principal_id,
                permission=req_acl.permission,
                actor_user_id=user.id,
                actor_email=user.email,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            await self._send_json(send, {"status": "ok", "message": "ACL granted"})
            return

        # Static SPA file distribution (Box mode, with path traversal prevention)
        if method == "GET":
            await self._handle_static_spa(path, send)
            return

        await self._send_json(send, {"error": "Not Found", "path": path}, status=404)

    # -------------------------------------------------------------------------
    # Authentication handlers
    # -------------------------------------------------------------------------
    def _host_slug(self, headers: dict[str, str]) -> str | None:
        """Canonical tenant slug for the request ``Host`` ({slug}-admin.<domain>), or None."""
        host = headers.get("host", "").split(":", 1)[0].strip()
        if not host or "." not in host:
            return None
        return normalize_slug(host)

    def _host_base_domain(self, headers: dict[str, str]) -> str | None:
        """Base domain (everything after the first DNS label), e.g. ``confessa.by``."""
        host = headers.get("host", "").split(":", 1)[0].strip()
        if "." not in host:
            return None
        return host.split(".", 1)[1]

    def _resolve_tenant(self, user: Any) -> UUID:
        """Tenant of the admin user; falls back to the oldest tenant in the DB.

        Previously a random ``uuid4()`` was used, so admins without ``tenant_id`` saw an
        empty dashboard/license/audit on every request.
        """
        if getattr(user, "tenant_id", None):
            return UUID(str(user.tenant_id))
        with self.session_factory() as session:
            stmt = select(orm.Tenant.id)
            if hasattr(orm.Tenant, "created_at"):
                stmt = stmt.order_by(orm.Tenant.created_at)
            row = session.execute(stmt.limit(1)).first()
        return row[0] if row is not None else uuid4()

    def _tenant_slug_by_id(self, tenant_id: UUID) -> str | None:
        """Looks up a tenant slug by id (routing check for the admin-host hardening)."""
        with self.session_factory() as session:
            row = session.execute(select(orm.Tenant.slug).where(orm.Tenant.id == tenant_id)).first()
        return str(row[0]) if row is not None else None

    def _widget_settings_payload(
        self, tenant_id: UUID | None, settings: WidgetAddressingSettings
    ) -> dict[str, Any]:
        """Serializes widget settings plus the read-only slug/page_url/snippet_code.

        The three extra fields are informational (ignored on PUT); returning them from both
        GET and PUT keeps the admin "Widget" section (snippet + page link) stable after a save.
        """
        payload = settings.model_dump(mode="json")
        slug = self._tenant_slug_by_id(tenant_id) if tenant_id else None
        page_url = ""
        snippet_code = ""
        if slug:
            page_url = self.settings.widget_public_base_url.format(slug=slug).rstrip("/")
            snippet_code = (
                f'<script src="{page_url}/widget/v1.js" data-tenant-slug="{slug}"></script>'
            )
        payload["slug"] = slug
        payload["page_url"] = page_url
        payload["snippet_code"] = snippet_code
        return payload

    def _get_widget_settings(self, tenant_id: UUID | None) -> WidgetAddressingSettings:
        """Reads the tenant's widget addressing settings (admin panel "Widget" section)."""
        if tenant_id is None:
            raise ValueError("Widget settings require a tenant-scoped admin")
        with self.session_factory() as session:
            row = session.execute(
                select(
                    orm.Tenant.widget_snippet_enabled,
                    orm.Tenant.widget_page_mode,
                    orm.Tenant.widget_allowed_emails,
                    orm.Tenant.widget_allowed_domains,
                ).where(orm.Tenant.id == tenant_id)
            ).first()
        if row is None:
            raise ValueError(f"Tenant {tenant_id} not found")
        return WidgetAddressingSettings(
            widget_snippet_enabled=bool(row[0]),
            widget_page_mode=row[1] or "disabled",
            widget_allowed_emails=list(row[2] or []),
            widget_allowed_domains=list(row[3] or []),
        )

    def _update_widget_settings(
        self, tenant_id: UUID | None, settings: WidgetAddressingSettings
    ) -> WidgetAddressingSettings:
        """Persists the tenant's widget addressing settings and returns the stored values."""
        if tenant_id is None:
            raise ValueError("Widget settings require a tenant-scoped admin")
        normalized_emails = [e.strip().lower() for e in settings.widget_allowed_emails if e.strip()]
        normalized_domains = [
            d.strip().lower().lstrip("@") for d in settings.widget_allowed_domains if d.strip()
        ]
        with self.session_factory() as session, session.begin():
            tenant = session.get(orm.Tenant, tenant_id)
            if tenant is None:
                raise ValueError(f"Tenant {tenant_id} not found")
            tenant.widget_snippet_enabled = settings.widget_snippet_enabled
            tenant.widget_page_mode = settings.widget_page_mode
            tenant.widget_allowed_emails = normalized_emails
            tenant.widget_allowed_domains = normalized_domains
        return WidgetAddressingSettings(
            widget_snippet_enabled=settings.widget_snippet_enabled,
            widget_page_mode=settings.widget_page_mode,
            widget_allowed_emails=normalized_emails,
            widget_allowed_domains=normalized_domains,
        )

    async def _redirect_to_own_admin(
        self, send: Callable[[dict[str, Any]], Any], owner_slug: str, headers: dict[str, str]
    ) -> None:
        """Soft 302 to the caller's own ``{slug}-admin.<domain>`` host (cookie is domain-wide)."""
        base = self._host_base_domain(headers) or (
            (self.settings.session_cookie_domain or "").lstrip(".") or "confessa.by"
        )
        location = f"https://{owner_slug}-admin.{base}/"
        await send(
            {
                "type": "http.response.start",
                "status": 302,
                "headers": [[b"location", location.encode("latin1")]],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    async def _handle_login(
        self,
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
        headers: dict[str, str],
        client_ip: str,
        user_agent: str | None,
    ) -> None:
        host_slug = self._host_slug(headers)

        # Addressing hardening (no oracle): an already-logged-in caller who opened someone else's
        # `-admin` host is softly redirected to their own, instead of being shown a login form.
        cookies = _parse_cookies(headers.get("cookie", ""))
        existing_token = cookies.get(self.settings.session_cookie_name)
        if existing_token and host_slug:
            try:
                existing = verify_admin_session_jwt(existing_token, secret=self.jwt_secret)
                existing_tid = existing.get("tenant_id")
                if existing_tid:
                    owner_slug = self._tenant_slug_by_id(UUID(str(existing_tid)))
                    if owner_slug and owner_slug != host_slug:
                        await self._redirect_to_own_admin(send, owner_slug, headers)
                        return
            except Exception:  # noqa: BLE001 - invalid/expired cookie just falls through to login
                pass

        body = await self._read_json(receive)
        req = AdminLoginRequest.model_validate(body)

        # Look up user in DB
        db_user = self.service.get_admin_user_db_by_email_sync(req.email)
        if not db_user:
            self.service.log_auth_event(
                tenant_id=None,
                actor_user_id=None,
                actor_email=req.email,
                event_type="login_failed",
                ip_address=client_ip,
                user_agent=user_agent,
                payload={"reason": "user_not_found"},
            )
            raise AuthError("Invalid email or password", status_code=401)

        if not db_user.is_active:
            raise AuthError("Account is deactivated", status_code=403)

        if not verify_password(req.password, db_user.hashed_password):
            self.service.log_auth_event(
                tenant_id=db_user.tenant_id,
                actor_user_id=db_user.id,
                actor_email=db_user.email,
                event_type="login_failed",
                ip_address=client_ip,
                user_agent=user_agent,
                payload={"reason": "password_mismatch"},
            )
            raise AuthError("Invalid email or password", status_code=401)

        # Enforce 2FA TOTP check
        is_admin_role = db_user.role == AdminRole.ADMIN.value
        totp_req_admin = is_admin_role and self.settings.totp_required_for_admin

        mfa_verified = True
        if db_user.totp_enabled:
            if not req.totp_code or not db_user.totp_secret:
                raise AuthError("2FA TOTP code required", status_code=401)
            if not verify_totp_code(db_user.totp_secret, req.totp_code):
                self.service.log_auth_event(
                    tenant_id=db_user.tenant_id,
                    actor_user_id=db_user.id,
                    actor_email=db_user.email,
                    event_type="login_failed",
                    ip_address=client_ip,
                    user_agent=user_agent,
                    payload={"reason": "invalid_totp"},
                )
                raise AuthError("Invalid 2FA TOTP code", status_code=401)
        elif totp_req_admin:
            # Mandatory 2FA for the admin role is not yet enrolled: issue a LIMITED session
            # (mfa=False) that can only reach /auth/me and /auth/2fa/* until enrollment completes.
            mfa_verified = False

        # Addressing hardening (no oracle): credentials valid, but the login was submitted on a
        # foreign `{slug}-admin` host. Fail with the SAME neutral 401 as a bad password so the
        # endpoint never reveals that this email belongs to a different tenant / correct URL.
        if host_slug and db_user.tenant_id is not None:
            owner_slug = self._tenant_slug_by_id(db_user.tenant_id)
            if owner_slug and owner_slug != host_slug:
                self.service.log_auth_event(
                    tenant_id=db_user.tenant_id,
                    actor_user_id=db_user.id,
                    actor_email=db_user.email,
                    event_type="login_failed",
                    ip_address=client_ip,
                    user_agent=user_agent,
                    payload={"reason": "wrong_admin_host"},
                )
                raise AuthError(
                    "Invalid address, email or password. Check the link from your email.",
                    status_code=401,
                )

        user_read = AdminUserRead(
            id=db_user.id,
            tenant_id=db_user.tenant_id,
            email=db_user.email,
            role=AdminRole(db_user.role),
            is_active=db_user.is_active,
            is_superuser=db_user.is_superuser,
            is_verified=db_user.is_verified,
            totp_enabled=db_user.totp_enabled,
            created_at=db_user.created_at,
            updated_at=db_user.updated_at,
        )

        # Create session JWT
        token = create_admin_session_jwt(
            user_id=user_read.id,
            email=user_read.email,
            role=user_read.role,
            tenant_id=user_read.tenant_id,
            secret=self.jwt_secret,
            ttl_seconds=self.settings.session_ttl_seconds,
            mfa_verified=mfa_verified,
        )

        csrf_token = generate_csrf_token()
        # Bound CSRF store
        if len(self._csrf_store) > 10000:
            self._csrf_store.clear()
        self._csrf_store[token] = csrf_token

        self.service.log_auth_event(
            tenant_id=db_user.tenant_id,
            actor_user_id=db_user.id,
            actor_email=db_user.email,
            event_type="login",
            ip_address=client_ip,
            user_agent=user_agent,
        )

        cookie_val = self._build_session_cookie(token)

        response_obj = AdminLoginResponse(
            user=user_read, csrf_token=csrf_token, mfa_required=not mfa_verified
        )
        payload_bytes = json.dumps(response_obj.model_dump(mode="json")).encode("utf-8")

        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"content-type", b"application/json"],
                    [b"content-length", str(len(payload_bytes)).encode("ascii")],
                    [b"set-cookie", cookie_val.encode("ascii")],
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload_bytes})

    async def _handle_logout(
        self,
        send: Callable[[dict[str, Any]], Any],
        headers: dict[str, str],
        client_ip: str,
        user_agent: str | None,
    ) -> None:
        cookies = _parse_cookies(headers.get("cookie", ""))
        session_token = cookies.get(self.settings.session_cookie_name)
        if session_token:
            if session_token in self._csrf_store:
                del self._csrf_store[session_token]
            try:
                payload = verify_admin_session_jwt(session_token, secret=self.jwt_secret)
                uid_str = payload.get("sub")
                if uid_str:
                    self.service.log_auth_event(
                        tenant_id=UUID(payload["tenant_id"]) if payload.get("tenant_id") else None,
                        actor_user_id=UUID(uid_str),
                        actor_email=payload.get("email"),
                        event_type="logout",
                        ip_address=client_ip,
                        user_agent=user_agent,
                    )
            except Exception:
                pass

        cookie_val = (
            f"{self.settings.session_cookie_name}=; Path=/api/v1; Max-Age=0; HttpOnly; "
            f"SameSite={self.settings.session_cookie_samesite.capitalize()}"
        )
        if self.settings.session_cookie_domain:
            # Must mirror the login Domain= or the browser keeps the domain-wide cookie on logout.
            cookie_val += f"; Domain={self.settings.session_cookie_domain}"
        if self.settings.session_cookie_secure:
            cookie_val += "; Secure"
        res_bytes = b'{"status":"ok","message":"Logged out"}'
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"content-type", b"application/json"],
                    [b"content-length", str(len(res_bytes)).encode("ascii")],
                    [b"set-cookie", cookie_val.encode("ascii")],
                ],
            }
        )
        await send({"type": "http.response.body", "body": res_bytes})

    # -------------------------------------------------------------------------
    # Ingest document upload
    # -------------------------------------------------------------------------
    async def _handle_document_upload(
        self,
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
        headers: dict[str, str],
        tenant_id: UUID,
        user: AdminUserRead,
        client_ip: str,
        user_agent: str | None,
    ) -> None:
        """Accepts ``multipart/form-data`` (``files`` + ``access_level``) or legacy JSON
        (``file_name`` + ``content_b64``); validates, stores, enqueues and reports per file."""
        policy = await asyncio.to_thread(self._upload_policy, tenant_id)
        max_bytes = policy.max_bytes
        request_limit = policy.platform_limit_mb * MB + MB
        declared = headers.get("content-length", "")
        too_large = declared.isdigit() and int(declared) > request_limit
        raw = None if too_large else await self._read_body(receive, limit=request_limit)
        if raw is None:
            await self._send_upload_error(
                send,
                413,
                "request_too_large",
                f"Request exceeds the platform ceiling of {policy.platform_limit_mb} MB per "
                f"request (UPLOAD_HARD_MAX_MB). Upload fewer or smaller files at a time.",
            )
            return
        content_type = headers.get("content-type", "")
        try:
            files, access_raw = _parse_upload(raw, content_type)
            access_level = AccessLevel(int(access_raw or 0))
        except (ValueError, binascii.Error) as exc:
            await self._send_upload_error(send, 400, "bad_request", str(exc))
            return
        if not files:
            await self._send_upload_error(send, 400, "no_files", "No files in request")
            return
        if len(files) > policy.max_files:
            await self._send_upload_error(
                send,
                413,
                "too_many_files",
                f"Too many files: {len(files)}. The platform allows at most "
                f"{policy.max_files} files per upload (UPLOAD_MAX_FILES_PER_REQUEST).",
            )
            return

        storage: StoragePolicy | None = None
        known_hashes: set[str] = set()
        if tenant_id is not None:
            storage = await asyncio.to_thread(self._storage_policy, tenant_id)
            known_hashes = await asyncio.to_thread(self._tenant_hashes, tenant_id)
        used_bytes = storage.used_bytes if storage is not None else 0

        results: list[dict[str, Any]] = []
        for raw_name, content, mime in files:
            file_name = _sanitize_file_name(raw_name)
            ext = Path(file_name).suffix.lower()
            if not content:
                results.append(_upload_err(file_name, 400, "empty_file", "File is empty"))
                continue
            if len(content) > max_bytes:
                results.append(file_too_large_error(policy, file_name, len(content)))
                continue
            if ext not in ALLOWED_UPLOAD_EXTENSIONS:
                results.append(
                    _upload_err(file_name, 415, "unsupported_type", f"Unsupported type: {ext}")
                )
                continue
            content_hash = hashlib.sha256(content).hexdigest()
            is_new = content_hash not in known_hashes
            if storage is not None and is_new and used_bytes + len(content) > storage.quota_bytes:
                results.append(storage_quota_error(storage, file_name, len(content), used_bytes))
                continue
            if not mime or mime == "application/octet-stream":
                mime = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
            try:
                doc_item = await self.service.upload_document(
                    tenant_id=tenant_id,
                    file_name=file_name,
                    content=content,
                    mime_type=mime,
                    access_level=access_level,
                    actor_user_id=user.id,
                    actor_email=user.email,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
            except Exception as exc:
                logger.exception("upload failed tenant=%s file=%s", tenant_id, file_name)
                if isinstance(exc, OSError):
                    results.append(
                        _upload_err(
                            file_name,
                            502,
                            "storage_error",
                            "File storage is unavailable. Please try again later "
                            "or contact the platform administrator.",
                        )
                    )
                    continue
                message = str(exc) or type(exc).__name__
                results.append(_upload_err(file_name, 502, "upload_failed", message))
                continue
            if is_new:
                used_bytes += len(content)
                known_hashes.add(content_hash)
            results.append(
                {
                    "file_name": file_name,
                    "status": "ok",
                    "document": doc_item.model_dump(mode="json"),
                }
            )

        ok = [r for r in results if r["status"] == "ok"]
        status = 201 if ok else int(results[0]["http_status"])
        payload: dict[str, Any] = {"results": results}
        if len(results) == 1 and ok:
            payload.update(ok[0]["document"])  # backwards-compatible single-document shape
        elif not ok:
            first = {k: v for k, v in results[0].items() if k not in ("status", "http_status")}
            payload.update(first)
        await self._send_json(send, payload, status=status)

    def _storage_policy(self, tenant_id: UUID) -> StoragePolicy:
        with self.session_factory() as session:
            return load_storage_policy(session, self.settings, tenant_id)

    def _tenant_hashes(self, tenant_id: UUID) -> set[str]:
        with self.session_factory() as session:
            rows = session.execute(
                select(orm.Document.content_hash).where(orm.Document.tenant_id == tenant_id)
            ).all()
        return {r[0] for r in rows}

    def _upload_policy(self, tenant_id: UUID | None) -> UploadPolicy:
        """Effective upload policy: tenant override (backoffice) capped by the platform."""
        config: dict[str, Any] | None = None
        if tenant_id is not None:
            with self.session_factory() as session:
                row = session.execute(
                    select(orm.Tenant.config).where(orm.Tenant.id == tenant_id)
                ).first()
            config = dict(row[0] or {}) if row is not None else None
        return resolve_upload_policy(self.settings, config)

    async def _send_upload_error(
        self, send: Callable[[dict[str, Any]], Any], status: int, code: str, message: str
    ) -> None:
        await self._send_json(send, {"error": message, "code": code}, status=status)

    async def _read_body(self, receive: Callable[[], Any], limit: int) -> bytes | None:
        # bytearray appends in amortised O(1); ``bytes +=`` re-copied the whole buffer per chunk.
        body = bytearray()
        while True:
            message = await receive()
            chunk: bytes = message.get("body", b"")
            body += chunk
            if len(body) > limit:
                return None
            if not message.get("more_body", False):
                return bytes(body)

    # -------------------------------------------------------------------------
    # SSE Live Ingest Stream
    # -------------------------------------------------------------------------
    async def _handle_sse_stream(
        self,
        send: Callable[[dict[str, Any]], Any],
        tenant_id: UUID,
        receive: Callable[[], Any] | None = None,
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"content-type", b"text/event-stream"],
                    [b"cache-control", b"no-cache"],
                    [b"connection", b"keep-alive"],
                    [b"x-accel-buffering", b"no"],
                ],
            }
        )

        # Stop the stream as soon as the client disconnects; otherwise the generator
        # (LISTEN connection + periodic DB polling) lives forever and starves pools.
        disconnected = asyncio.Event()

        async def _watch_disconnect() -> None:
            if receive is None:
                return
            while True:
                message = await receive()
                if message.get("type") == "http.disconnect":
                    disconnected.set()
                    return

        watcher = asyncio.create_task(_watch_disconnect())
        gen = self.service.stream_ingest_events(tenant_id, poll_interval=1.5)
        try:
            while not disconnected.is_set():
                next_chunk = asyncio.ensure_future(gen.__anext__())
                disconnect_wait = asyncio.ensure_future(disconnected.wait())
                done, _ = await asyncio.wait(
                    {next_chunk, disconnect_wait}, return_when=asyncio.FIRST_COMPLETED
                )
                if next_chunk not in done:
                    next_chunk.cancel()
                    break
                disconnect_wait.cancel()
                try:
                    chunk = next_chunk.result()
                except StopAsyncIteration:
                    break
                await send(
                    {
                        "type": "http.response.body",
                        "body": chunk.encode("utf-8"),
                        "more_body": True,
                    }
                )
        finally:
            watcher.cancel()
            with contextlib.suppress(RuntimeError, asyncio.CancelledError):
                await gen.aclose()

    # -------------------------------------------------------------------------
    # Static SPA file distribution with Path Traversal Protection
    # -------------------------------------------------------------------------
    async def _handle_static_spa(self, path: str, send: Callable[[dict[str, Any]], Any]) -> None:
        dist_dir = Path("apps/admin/dist").resolve()
        if not dist_dir.exists():
            await self._send_json(
                send,
                {"error": "Admin SPA dist folder not found", "path": path},
                status=404,
            )
            return

        clean_path = path.lstrip("/")
        if clean_path.startswith("admin/"):
            clean_path = clean_path[len("admin/") :]

        target_file = (dist_dir / clean_path).resolve()

        # Strict containment check against path traversal
        if not str(target_file).startswith(str(dist_dir)):
            await self._send_json(
                send, {"error": "Forbidden", "message": "Access denied"}, status=403
            )
            return

        if not target_file.exists() or target_file.is_dir():
            if path.startswith("/api/"):
                await self._send_json(send, {"error": "Not Found", "path": path}, status=404)
                return
            target_file = (dist_dir / "index.html").resolve()

        if not target_file.exists():
            await self._send_json(send, {"error": "index.html not found"}, status=404)
            return

        mime_type, _ = mimetypes.guess_type(str(target_file))
        mime_type = mime_type or "application/octet-stream"

        content = target_file.read_bytes()
        # Vite emits content-hashed files under assets/ -> safe to cache forever. index.html
        # must always be revalidated, otherwise browsers/Cloudflare keep serving the old
        # bundle after a deploy.
        if target_file.parent == (dist_dir / "assets").resolve():
            cache_control = b"public, max-age=31536000, immutable"
        else:
            cache_control = b"no-cache, no-store, must-revalidate"
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"content-type", mime_type.encode("ascii")],
                    [b"content-length", str(len(content)).encode("ascii")],
                    [b"cache-control", cache_control],
                ],
            }
        )
        await send({"type": "http.response.body", "body": content})

    # -------------------------------------------------------------------------
    # Helper utilities
    # -------------------------------------------------------------------------
    async def _read_json(self, receive: Callable[[], Any]) -> dict[str, Any]:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))  # type: ignore[no-any-return]
        except Exception as exc:
            raise ValueError(f"Malformed JSON body: {exc}") from exc

    async def _send_json(
        self,
        send: Callable[[dict[str, Any]], Any],
        payload: Any,
        status: int = 200,
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        hdrs = headers or []
        hdrs.extend(
            [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ]
        )
        await send({"type": "http.response.start", "status": status, "headers": hdrs})
        await send({"type": "http.response.body", "body": body})


# The module-level ASGI instance for `uvicorn services.api.admin_app:app`
# (core/eval_and_ops.md §3.2): the private Admin contour runs on 127.0.0.1:8001,
# mirroring the widget contour's `app = WidgetAPIApp()`.
app = AdminAPIApp()
