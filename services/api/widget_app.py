"""Widget API application (`services/api/widget_app.py`).

The public, anonymous, high-load contour (`core/eval_and_ops.md` §3.2, `core/channels.md` §5).
Runs on a separate process/port (0.0.0.0:8002) for independent scaling and DDoS isolation.

Endpoints:
- `POST /api/v1/widget/session`: Two-step session handshake with Origin check;
- `GET /api/v1/widget/config`: Public branding and channel capabilities;
- `POST /api/v1/chat/stream`: SSE chat streaming with server-side rate-limiting;
- `GET /widget/v1.js`: Widget embed bundle serving;
- `GET /healthz`: Public liveness healthcheck.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Callable
from html import escape as html_escape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID, uuid4

from rag_core.channels.branding import sanitize_widget_branding
from rag_core.channels.capabilities import get_channel_capabilities
from rag_core.channels.rate_limit import InMemoryRateLimiter, RateLimitExceeded
from rag_core.channels.rest_sse import RestSSEChannel, format_sse_event
from rag_core.channels.session import (
    SessionSecurityError,
    build_widget_user_context,
    create_magic_link_token,
    create_session_jwt,
    email_allowed_for_widget,
    validate_origin,
    verify_magic_link_token,
    verify_session_jwt,
)
from rag_core.contracts.enums import AccessLevel, ChannelType
from rag_core.contracts.interfaces import BaseTenantResolver
from rag_core.contracts.models import (
    TenantContext,
    WebWidgetSessionRequest,
    WebWidgetSessionResponse,
    WidgetBranding,
)
from rag_core.contracts.settings import Settings
from rag_core.db.session import (
    CURRENT_ACCESS_LEVEL,
    CURRENT_TENANT_ID,
    build_rls_session_factory,
    build_session_factory,
)
from rag_core.generation.pipeline import GenerationPipeline, build_generation_pipeline
from rag_core.ingestion.embedder import BgeM3Embedder
from rag_core.notifications.email import EmailDeliveryError, send_email
from rag_core.notifications.templates import render_email
from rag_core.retrieval.pipeline import build_search_pipeline
from rag_core.tenancy.resolver import SqlAlchemyTenantResolver, normalize_slug

logger = logging.getLogger(__name__)


_MARK_SVG = (
    '<svg class="mark" viewBox="0 0 32 32" aria-hidden="true"><defs><linearGradient id="cg" '
    'x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#B9B5FF"/>'
    '<stop offset="1" stop-color="#2F2FE0"/></linearGradient></defs>'
    '<path d="M16 2c8 0 14 5 14 13s-5 15-14 15S2 24 2 16 8 2 16 2z" fill="url(#cg)"/></svg>'
)


def _page_shell(title: str, body: str, *, layout: str = "card") -> str:
    """Wraps a body fragment into a minimal, self-contained, no-dependency HTML document.

    Styled with the Confessa final Aura tokens (docs/brand/BRAND.md), light and dark.
    ``layout="chat"`` renders a branded header plus a full-height chat column.
    """
    safe_title = html_escape(title)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex">'
        f"<title>{safe_title}</title>"
        "<style>"
        ":root{--bg:#F5F4F0;--surf:#FFFFFF;--ink:#0F0F12;--muted:#6B6A66;--line:#E5E3DD;"
        "--accent:#2F2FE0;--accent-h:#2323B8;--aura:#B9B5FF;--on-accent:#FFFFFF;--field:#F5F4F0;"
        "--spark:#D4FF3A;color-scheme:light dark}"
        "@media (prefers-color-scheme:dark){:root{--bg:#0F0F12;--surf:#18181D;--ink:#F5F4F0;"
        "--muted:#A1A1AA;--line:#2C2C35;--accent:#6B6BFF;--accent-h:#8A8AFF;--aura:#2F2FE0;"
        "--field:#0F0F12}}"
        "*{box-sizing:border-box}"
        "body{font-family:'Geist','Satoshi',system-ui,-apple-system,'Segoe UI',Arial,sans-serif;"
        "margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "font-size:16px;color:var(--ink);background:var(--bg);-webkit-font-smoothing:antialiased}"
        "body:before{content:'';position:fixed;top:-25vmax;right:-20vmax;width:70vmax;"
        "height:70vmax;background:radial-gradient(closest-side,var(--aura),transparent);"
        "opacity:.45;pointer-events:none;z-index:-1}"
        "body.chat{flex-direction:column;align-items:stretch;justify-content:flex-start;"
        "height:100vh;height:100dvh;padding:0 16px 16px}"
        ".top{display:flex;align-items:center;gap:10px;max-width:760px;width:100%;"
        "margin:0 auto;padding:18px 4px}"
        ".mark{width:30px;height:30px;flex:none}"
        ".word{font-size:22px;font-weight:700;letter-spacing:-.6px}"
        ".tag{color:var(--muted);font-size:14px;margin-left:auto;display:flex;align-items:center;"
        "gap:8px}"
        ".tag:before{content:'';width:8px;height:8px;border-radius:50%;background:var(--spark)}"
        "@media (max-width:520px){.tag{display:none}}"
        ".stage{flex:1;min-height:0;width:100%}"
        ".card{max-width:440px;width:calc(100% - 32px);margin:16px;padding:40px 36px;"
        "background:var(--surf);border:1px solid var(--line);border-radius:28px;"
        "box-shadow:0 30px 80px -30px rgba(47,47,224,.35)}"
        ".card .mark{width:44px;height:44px;margin-bottom:20px}"
        "h1{font-weight:700;font-size:30px;line-height:1.1;letter-spacing:-.8px;margin:0 0 10px}"
        "p{color:var(--muted);line-height:1.55;margin:0 0 8px}"
        "input{width:100%;padding:14px 20px;margin:16px 0 12px;border:1px solid var(--line);"
        "border-radius:999px;font:inherit;min-height:48px;background:var(--field);color:var(--ink)}"
        "input::placeholder{color:var(--muted)}"
        "input:focus{outline:none;border-color:var(--accent);"
        "box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 25%,transparent)}"
        "button{width:100%;padding:12px 24px;border:0;border-radius:999px;"
        "background:var(--accent);color:var(--on-accent);font:inherit;font-weight:600;"
        "cursor:pointer;min-height:48px;transition:background .15s}"
        "button:hover{background:var(--accent-h)}</style></head>"
        f'<body class="{html_escape(layout, quote=True)}">{body}</body></html>'
    )


def _render_not_activated_page() -> str:
    """Neutral screen for a disabled / unknown chat page."""
    return _page_shell(
        "Widget not activated",
        f'<div class="card">{_MARK_SVG}<h1>Widget not activated</h1>'
        "<p>This chat is currently unavailable.</p></div>",
    )


def _render_link_invalid_page() -> str:
    """Neutral screen for an invalid or expired magic link."""
    return _page_shell(
        "Link is invalid",
        f'<div class="card">{_MARK_SVG}<h1>Link is invalid</h1>'
        "<p>The link is expired or invalid. Please request a new sign-in link.</p></div>",
    )


def _render_magic_link_form(slug: str) -> str:
    """Private-mode screen: a single email field that requests a magic link."""
    body = (
        f'<div class="card">{_MARK_SVG}<h1>Sign in to chat</h1>'
        "<p>Enter your email and we'll send you a sign-in link.</p>"
        '<form id="f"><input id="email" type="email" required '
        'placeholder="you@example.com">'
        '<button type="submit">Get the link</button></form>'
        '<p id="msg"></p></div>'
        "<script>document.getElementById('f').addEventListener('submit',async function(e){"
        "e.preventDefault();var em=document.getElementById('email').value;"
        "await fetch('/api/v1/widget/magic-link',{method:'POST',"
        "headers:{'Content-Type':'application/json'},body:JSON.stringify({email:em})});"
        "document.getElementById('msg').textContent="
        "'If the address is allowed, an email has been sent. Please check your inbox.';});</script>"
    )
    return _page_shell("Sign in to chat", body)


_WIDGET_DIST = Path(__file__).resolve().parent.parent.parent / "apps" / "widget" / "dist"


def _widget_bundle() -> tuple[bytes | None, str]:
    """Returns the built widget bundle and a short content hash used for cache-busting.

    Files are picked deterministically (sorted, ``index-*`` entry chunk preferred) so a future
    vendor chunk cannot make the served file random. ``(None, "")`` when no bundle is built.
    """
    assets = _WIDGET_DIST / "assets"
    if not assets.is_dir():
        return None, ""
    files = sorted(assets.glob("*.js"))
    if not files:
        return None, ""
    entry = next((f for f in files if f.name.startswith("index")), files[0])
    content = entry.read_bytes()
    return content, hashlib.sha256(content).hexdigest()[:12]


def _render_chat_page(slug: str, session_token: str | None) -> str:
    """Full-screen chat page (public or post-magic-link); session token injected when present.

    Mounts the real ``<rag-widget>`` web component and loads the embed bundle from
    ``/widget/v1.js`` (served off the tenant subdomain). A ``data-session-token`` is injected
    for the post-magic-link flow so the widget skips the anonymous handshake (which is refused
    for ``private`` chat pages) and talks to the chat stream with the minted session straight away.
    """
    safe_slug = html_escape(slug, quote=True)
    # Versioned URL: every release changes the hash, so browsers never reuse a stale bundle.
    _, version = _widget_bundle()
    version_qs = f"?v={version}" if version else ""
    token_attr = (
        f' data-session-token="{html_escape(session_token, quote=True)}"' if session_token else ""
    )
    body = (
        f'<header class="top">{_MARK_SVG}<span class="word">confessa</span>'
        '<span class="tag">Here you will be heard.</span></header>'
        '<main class="stage">'
        f'<rag-widget data-tenant-slug="{safe_slug}" data-open="true" data-layout="page"'
        f"{token_attr}></rag-widget></main>"
        f'<script src="/widget/v1.js{version_qs}"></script>'
    )
    return _page_shell("Chat", body, layout="chat")


class WidgetAPIApp:
    """Public ASGI Application for the Web Widget contour."""

    def __init__(
        self,
        settings: Settings | None = None,
        generation_pipeline: GenerationPipeline | None = None,
        tenants: dict[str, TenantContext] | None = None,
        brandings: dict[str, WidgetBranding] | None = None,
        rate_limiter: InMemoryRateLimiter | None = None,
        tenant_resolver: BaseTenantResolver | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.pipeline = generation_pipeline
        self.tenant_resolver = tenant_resolver
        # Fail-closed: no tenant is served until a registry or a BaseTenantResolver is wired.
        # The public contour must never fall back to a baked-in default tenant.
        self.tenants: dict[str, TenantContext] = tenants if tenants is not None else {}
        self.brandings: dict[str, WidgetBranding] = brandings if brandings is not None else {}
        self.rate_limiter = rate_limiter or InMemoryRateLimiter(
            max_requests_per_minute=self.settings.widget_rate_limit_per_minute
        )
        # Fail-closed secret: Use configured JWT secret, or generate a cryptographically
        # secure random ephemeral secret on initialization if none was configured
        self.jwt_secret = self.settings.jwt_secret or secrets.token_urlsafe(32)
        self.sse_channel = RestSSEChannel()

    async def _resolve_tenant(self, slug: str) -> TenantContext | None:
        """Resolves tenant from in-memory registry or BaseTenantResolver.

        ``slug`` may be a bare slug (``acme``), a ``{slug}-admin`` label or a full host
        (``acme.confessa.by``); it is normalized to the canonical tenant slug before the
        in-memory lookup so the public contour and the on-demand-TLS gate agree on routing.
        """
        normalized = normalize_slug(slug)
        if normalized in self.tenants:
            return self.tenants[normalized]
        if self.tenant_resolver is not None:
            try:
                resolved = await self.tenant_resolver.resolve_tenant(slug)
                if resolved and resolved.is_active:
                    return resolved
            except Exception as exc:
                logger.warning("Tenant resolver failed for slug %s: %s", slug, exc)
        return None

    def register_tenant(
        self, tenant: TenantContext, branding: WidgetBranding | None = None
    ) -> None:
        """Registers a tenant and optional branding in memory."""
        self.tenants[tenant.slug] = tenant
        if branding:
            self.brandings[tenant.slug] = sanitize_widget_branding(branding)

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
    ) -> None:
        """ASGI 3.0 entry point."""
        if scope["type"] != "http":
            return

        method = scope["method"].upper()
        path = scope["path"].rstrip("/") or "/"
        headers = {
            k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])
        }
        client = scope.get("client") or ("127.0.0.1", 0)
        client_ip = client[0]

        if path == "/healthz" and method == "GET":
            await self._send_json(send, 200, {"status": "ok", "contour": "widget-api"})
            return

        if path == "/" and method == "GET":
            await self._handle_widget_page(headers, send)
            return

        if path == "/api/v1/widget/magic-link" and method == "POST":
            await self._handle_magic_link_request(receive, send, headers)
            return

        if path == "/api/v1/widget/magic-link/verify" and method == "GET":
            await self._handle_magic_link_verify(scope, send, headers)
            return

        if path == "/api/v1/widget/session" and method == "POST":
            await self._handle_session(receive, send, headers)
            return

        if path == "/api/v1/widget/config" and method == "GET":
            await self._handle_config(scope, send)
            return

        if path == "/api/v1/chat/stream" and method == "POST":
            await self._handle_chat_stream(receive, send, headers, client_ip)
            return

        if path in ("/api/v1/chat/feedback", "/api/v1/widget/feedback") and method == "POST":
            await self._handle_feedback(receive, send, headers)
            return

        if path in ("/widget/v1.js", "/widget/v1"):
            await self._handle_static_widget_js(send, headers)
            return

        if path == "/api/v1/widget/tls-authorize" and method == "GET":
            await self._handle_tls_authorize(scope, send)
            return

        await self._send_json(send, 404, {"error": "Not Found", "path": path})

    async def _handle_tls_authorize(
        self,
        scope: dict[str, Any],
        send: Callable[[dict[str, Any]], Any],
    ) -> None:
        """Caddy on-demand-TLS gate: GET /api/v1/widget/tls-authorize?domain=<host>.

        Caddy issues a per-subdomain certificate ONLY when this endpoint returns 200, so a
        certificate is minted exclusively for hosts that map to a known, active tenant. This
        prevents on-demand-TLS abuse (an attacker pointing an arbitrary host at the VPS to force
        unbounded ACME issuance) and wires the public subdomain to a tenant ``slug`` via the same
        resolver used for session handshakes. Fail-closed: unknown/inactive -> 404.
        """
        qs = parse_qs(scope.get("query_string", b"").decode("latin1"))
        domain = (qs.get("domain") or [""])[0]
        if not domain:
            await self._send_json(send, 400, {"error": "Missing 'domain' query parameter"})
            return
        tenant = await self._resolve_tenant(domain)
        if not tenant or not tenant.is_active:
            await self._send_json(send, 404, {"error": f"No active tenant for host '{domain}'"})
            return
        await self._send_json(send, 200, {"status": "ok", "slug": tenant.slug})

    async def _handle_session(
        self,
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
        headers: dict[str, str],
    ) -> None:
        """Handles POST /api/v1/widget/session (Two-step session handshake)."""
        body_bytes = await self._read_body(receive)
        try:
            body_json = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            req = WebWidgetSessionRequest.model_validate(body_json)
        except Exception as exc:
            await self._send_json(send, 400, {"error": f"Invalid request body: {exc}"})
            return

        tenant = await self._resolve_tenant(req.slug)
        if not tenant or not tenant.is_active:
            await self._send_json(
                send, 404, {"error": f"Tenant '{req.slug}' not found or inactive"}
            )
            return

        # Resolve access level and user
        if req.auth_mode == "anonymous":
            # The anonymous handshake backs the public site snippet (Origin-gated) and the public
            # chat page. It is refused when the tenant exposes neither (disabled + snippet off) and
            # when the chat page is `private` (that path must go through the magic-link flow).
            if tenant.widget_page_mode == "private":
                await self._send_json(
                    send,
                    403,
                    {"error": "This widget requires a magic-link sign-in"},
                )
                return
            if tenant.widget_page_mode == "disabled" and not tenant.widget_snippet_enabled:
                await self._send_json(send, 403, {"error": "Widget is not activated"})
                return
            # Strict Origin allowlist validation without wildcards.
            # The self-hosted public chat page at `https://{slug}.confessa.by/` issues this
            # handshake from its own subdomain, which is never stored in `allowed_origins`
            # (that list is reserved for third-party embed sites). Trust the tenant's own
            # public base URL for the `public` page so the on-page chat is not refused with 403.
            allowed_origins = list(tenant.allowed_origins)
            if tenant.widget_page_mode == "public":
                self_origin = self.settings.widget_public_base_url.format(slug=tenant.slug).rstrip(
                    "/"
                )
                if self_origin not in allowed_origins:
                    allowed_origins.append(self_origin)
            origin = headers.get("origin")
            if not validate_origin(origin, allowed_origins):
                logger.warning(
                    "Rejected widget handshake for tenant '%s' with disallowed Origin '%s'",
                    req.slug,
                    origin,
                )
                await self._send_json(
                    send,
                    403,
                    {"error": "Origin not allowed by tenant policy"},
                )
                return
            user_id = uuid4()
            access_level = AccessLevel.PUBLIC
            subject = None
            group_ids: list[UUID] = []
        elif req.auth_mode == "magic_link":
            # Private chat page: only a valid, unexpired magic-link token grants a session.
            if tenant.widget_page_mode != "private":
                await self._send_json(
                    send, 403, {"error": "Magic-link sign-in is not enabled for this widget"}
                )
                return
            if not req.magic_token:
                await self._send_json(send, 401, {"error": "Missing magic_token"})
                return
            try:
                claims = verify_magic_link_token(req.magic_token, self.jwt_secret)
            except SessionSecurityError as exc:
                await self._send_json(send, 401, {"error": f"Invalid magic-link token: {exc}"})
                return
            if claims.get("tenant_id") != str(tenant.tenant_id):
                await self._send_json(send, 401, {"error": "Magic-link token tenant mismatch"})
                return
            user_id = uuid4()
            access_level = AccessLevel.PUBLIC
            subject = str(claims.get("email"))
            group_ids = []
        elif req.auth_mode == "oidc":
            if not req.id_token:
                await self._send_json(send, 401, {"error": "Missing id_token for oidc auth_mode"})
                return
            # Fail closed until verified IdP OIDC signature check and tenant claim mapping are wired
            await self._send_json(
                send,
                501,
                {"error": "OIDC auth_mode verification is not yet enabled on this contour"},
            )
            return
        else:
            await self._send_json(send, 400, {"error": f"Unsupported auth_mode: {req.auth_mode}"})
            return

        token = create_session_jwt(
            tenant_id=tenant.tenant_id,
            user_id=user_id,
            auth_mode=req.auth_mode,
            secret=self.jwt_secret,
            ttl_seconds=3600,
            access_level=access_level,
            group_ids=group_ids,
            subject=subject,
        )

        resp = WebWidgetSessionResponse(
            session_token=token,
            tenant_id=tenant.tenant_id,
            expires_in=3600,
            auth_mode=req.auth_mode,
        )
        await self._send_json(send, 200, resp.model_dump(mode="json"))

    async def _handle_config(
        self,
        scope: dict[str, Any],
        send: Callable[[dict[str, Any]], Any],
    ) -> None:
        """Handles GET /api/v1/widget/config."""
        query_string = scope.get("query_string", b"").decode("latin1")
        query_params = parse_qs(query_string)
        slug_list = query_params.get("slug")
        if not slug_list or not slug_list[0].strip():
            await self._send_json(send, 400, {"error": "Missing required query parameter 'slug'"})
            return
        slug = slug_list[0].strip()

        tenant = await self._resolve_tenant(slug)
        if not tenant:
            await self._send_json(send, 404, {"error": f"Tenant '{slug}' not found"})
            return

        raw_branding = self.brandings.get(slug, WidgetBranding())
        sanitized = sanitize_widget_branding(raw_branding)
        capabilities = get_channel_capabilities(ChannelType.WEB_WIDGET)

        data = {
            "slug": slug,
            "tenant_id": str(tenant.tenant_id),
            "deployment_mode": self.settings.deployment_mode.value,
            "branding": sanitized.model_dump(mode="json"),
            "capabilities": capabilities.model_dump(mode="json"),
        }
        await self._send_json(send, 200, data)

    async def _handle_chat_stream(
        self,
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
        headers: dict[str, str],
        client_ip: str,
    ) -> None:
        """Handles POST /api/v1/chat/stream with SSE response."""
        auth_header = headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            await self._send_json(send, 401, {"error": "Missing or invalid Authorization header"})
            return

        token = auth_header[len("Bearer ") :].strip()
        try:
            claims = verify_session_jwt(token, self.jwt_secret)
        except SessionSecurityError as exc:
            await self._send_json(send, 401, {"error": f"Unauthorized session token: {exc}"})
            return

        body_bytes = await self._read_body(receive)
        try:
            body_json = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            query_text = body_json.get("query") or body_json.get("message") or ""
            session_id = body_json.get("session_id") or body_json.get("conversation_id")
        except Exception as exc:
            await self._send_json(send, 400, {"error": f"Invalid JSON body: {exc}"})
            return

        if not query_text.strip():
            await self._send_json(send, 400, {"error": "Query text cannot be empty"})
            return

        # Rate limiting check by IP and session (claims['sub'])
        user_sub = claims.get("sub", "anon")
        rate_key = f"{client_ip}:{user_sub}"
        try:
            await self.rate_limiter.check_and_record(rate_key)
        except RateLimitExceeded as exc:
            await self._send_json(
                send,
                429,
                {"error": str(exc)},
                headers=[("retry-after", str(exc.retry_after))],
            )
            return

        user_ctx = build_widget_user_context(claims=claims)

        # Stream SSE response
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream; charset=utf-8"),
                    (b"cache-control", b"no-cache"),
                    (b"connection", b"keep-alive"),
                    (b"x-accel-buffering", b"no"),
                ],
            }
        )

        # Progress signal so the widget can show "searching" instead of a frozen "Thinking...".
        await send(
            {
                "type": "http.response.body",
                "body": format_sse_event("status", {"status": "searching"}).encode("utf-8"),
                "more_body": True,
            }
        )

        try:
            if self.pipeline is not None:
                # Use GenerationPipeline. Stamp the RLS tenant/access-level context so the
                # DB sessions the retrieval stack creates internally pass the
                # tenant_isolation_* RLS policies (storage_schema.md §4.0).
                CURRENT_TENANT_ID.set(user_ctx.tenant_id)
                CURRENT_ACCESS_LEVEL.set(int(user_ctx.access_level))
                try:
                    rag_resp = await self.pipeline.generate_response(
                        user=user_ctx,
                        query=query_text,
                        session_id=session_id,
                    )
                finally:
                    CURRENT_TENANT_ID.set(None)
                    CURRENT_ACCESS_LEVEL.set(None)

                async def token_generator() -> Any:
                    for token_word in rag_resp.answer.split(" "):
                        yield token_word + " "
                        await asyncio.sleep(0.01)

                async for frame in self.sse_channel.format_stream_events(
                    user_id=str(user_ctx.user_id),
                    token_stream=token_generator(),
                    citations_fn=lambda _: rag_resp.citations,
                    trace_id=rag_resp.trace_id,
                    confidence_passed=rag_resp.confidence_passed,
                ):
                    await send(
                        {
                            "type": "http.response.body",
                            "body": frame.encode("utf-8"),
                            "more_body": True,
                        }
                    )
                # Send terminal empty chunk
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"",
                        "more_body": False,
                    }
                )
            else:
                # Fallback mock response when no pipeline is wired
                async def mock_token_generator() -> Any:
                    mock_tokens = ["This ", "is ", "the ", "Enterprise ", "RAG ", "response."]
                    for tok in mock_tokens:
                        yield tok
                        await asyncio.sleep(0.01)

                async for frame in self.sse_channel.format_stream_events(
                    user_id=str(user_ctx.user_id),
                    token_stream=mock_token_generator(),
                    trace_id="mock_trace",
                ):
                    await send(
                        {
                            "type": "http.response.body",
                            "body": frame.encode("utf-8"),
                            "more_body": True,
                        }
                    )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"",
                        "more_body": False,
                    }
                )

        except Exception as exc:
            logger.exception("chat stream failed")
            err_msg = str(exc) or exc.__class__.__name__
            err_frame = format_sse_event("error", {"error": err_msg})
            await send(
                {
                    "type": "http.response.body",
                    "body": err_frame.encode("utf-8"),
                    "more_body": False,
                }
            )

    async def _handle_feedback(
        self,
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
        headers: dict[str, str],
    ) -> None:
        """Handles POST /api/v1/chat/feedback."""
        auth_header = headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            await self._send_json(send, 401, {"error": "Missing or invalid Authorization header"})
            return

        token = auth_header[7:].strip()
        try:
            claims = verify_session_jwt(token, self.jwt_secret)
        except SessionSecurityError as exc:
            await self._send_json(send, 401, {"error": f"Invalid session token: {exc}"})
            return

        tenant_id_str = claims.get("tenant_id")
        tenant_uuid = UUID(str(tenant_id_str)) if tenant_id_str else None

        body_bytes = await self._read_body(receive)
        try:
            body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
        except Exception:  # noqa: BLE001
            await self._send_json(send, 400, {"error": "Malformed JSON body"})
            return

        trace_id = body.get("trace_id")
        score = body.get("score") if body.get("score") is not None else body.get("feedback")
        comment = body.get("comment")

        if not trace_id or score is None:
            await self._send_json(
                send,
                400,
                {"error": "Missing required fields 'trace_id' and 'score' (or 'feedback')"},
            )
            return

        try:
            score_val = float(score)
        except (ValueError, TypeError):
            await self._send_json(send, 400, {"error": "Field 'score' must be numeric"})
            return

        if self.pipeline is not None:
            updated = await self.pipeline.session_manager.update_feedback(
                str(trace_id),
                feedback=int(score_val),
                feedback_comment=comment,
                tenant_id=tenant_uuid,
            )
            if updated:
                await self.pipeline.trace_manager.log_score(
                    str(trace_id),
                    name="user_feedback",
                    value=score_val,
                    comment=comment,
                )

        await self._send_json(
            send, 200, {"status": "ok", "message": "Feedback recorded", "trace_id": str(trace_id)}
        )

    async def _resolve_tenant_from_host(self, headers: dict[str, str]) -> TenantContext | None:
        """Resolves the tenant for the current request from the ``Host`` header.

        The chat page (``https://{slug}.confessa.by/``) and the snippet bundle both key off the
        subdomain, which ``normalize_slug`` reduces to the canonical tenant slug.
        """
        host = headers.get("host", "")
        if not host:
            return None
        return await self._resolve_tenant(host)

    async def _handle_widget_page(
        self,
        headers: dict[str, str],
        send: Callable[[dict[str, Any]], Any],
    ) -> None:
        """Renders GET / for the chat page per the tenant's ``widget_page_mode``.

        disabled -> neutral "not activated" screen; public -> anonymous full-screen chat;
        private -> an email form that requests a magic link.
        """
        tenant = await self._resolve_tenant_from_host(headers)
        if tenant is None or not tenant.is_active:
            await self._send_html(send, 404, _render_not_activated_page())
            return
        mode = tenant.widget_page_mode
        if mode == "public":
            await self._send_html(send, 200, _render_chat_page(tenant.slug, session_token=None))
        elif mode == "private":
            await self._send_html(send, 200, _render_magic_link_form(tenant.slug))
        else:
            await self._send_html(send, 200, _render_not_activated_page())

    async def _handle_magic_link_request(
        self,
        receive: Callable[[], Any],
        send: Callable[[dict[str, Any]], Any],
        headers: dict[str, str],
    ) -> None:
        """POST /api/v1/widget/magic-link - emails a one-time sign-in link to allowed addresses.

        The response is ALWAYS neutral ("if the address is allowed, a link has been sent") so the
        endpoint is not an oracle for which emails are provisioned. The email is only actually sent
        when the address matches the tenant's private-mode allowlists.
        """
        neutral = {"status": "ok", "message": "If the address is allowed, a link has been sent."}
        tenant = await self._resolve_tenant_from_host(headers)
        body_bytes = await self._read_body(receive)
        try:
            body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            email = str(body.get("email", "")).strip()
        except Exception:  # noqa: BLE001
            await self._send_json(send, 400, {"error": "Malformed JSON body"})
            return

        # Stay neutral even for an unknown/non-private tenant or a disallowed email.
        if (
            tenant is not None
            and tenant.is_active
            and tenant.widget_page_mode == "private"
            and email
            and email_allowed_for_widget(
                email, tenant.widget_allowed_emails, tenant.widget_allowed_domains
            )
        ):
            magic_token = create_magic_link_token(
                tenant_id=tenant.tenant_id,
                email=email,
                secret=self.jwt_secret,
                ttl_seconds=self.settings.widget_magic_link_ttl_seconds,
            )
            base = self.settings.widget_public_base_url.format(slug=tenant.slug).rstrip("/")
            link = f"{base}/api/v1/widget/magic-link/verify?token={magic_token}"
            subject = f"Your sign-in link for {tenant.name} chat"
            text_body = (
                f"Hello!\n\nFollow this link to open the chat (the link is valid for a "
                f"limited time):\n{link}\n\nIf you did not request sign-in, simply "
                f"ignore this email."
            )
            html_body = render_email(
                f"Sign in to {tenant.name} chat",
                [
                    "Hello!",
                    "Click the button to open the chat. The link is valid for a limited time.",
                ],
                cta_label="Open chat",
                cta_url=link,
                footer="If you did not request sign-in, simply ignore this email.",
            )
            try:
                await asyncio.to_thread(
                    send_email, email, subject, html_body, text_body, settings=self.settings
                )
            except EmailDeliveryError as exc:
                # Log, but keep the response neutral so delivery problems are not an oracle.
                logger.warning("Magic-link email delivery failed: %s", exc)

        await self._send_json(send, 200, neutral)

    async def _handle_magic_link_verify(
        self,
        scope: dict[str, Any],
        send: Callable[[dict[str, Any]], Any],
        headers: dict[str, str],
    ) -> None:
        """GET /api/v1/widget/magic-link/verify?token=... - validates and opens the chat.

        On a valid token (signature + TTL + tenant match) a widget session JWT is minted and the
        chat page is rendered with the session already injected.
        """
        qs = parse_qs(scope.get("query_string", b"").decode("latin1"))
        token = (qs.get("token") or [""])[0]
        tenant = await self._resolve_tenant_from_host(headers)
        if tenant is None or not tenant.is_active or tenant.widget_page_mode != "private":
            await self._send_html(send, 404, _render_not_activated_page())
            return
        try:
            claims = verify_magic_link_token(token, self.jwt_secret)
        except SessionSecurityError:
            await self._send_html(send, 401, _render_link_invalid_page())
            return
        if claims.get("tenant_id") != str(tenant.tenant_id):
            await self._send_html(send, 401, _render_link_invalid_page())
            return

        session_token = create_session_jwt(
            tenant_id=tenant.tenant_id,
            user_id=uuid4(),
            auth_mode="magic_link",
            secret=self.jwt_secret,
            ttl_seconds=3600,
            access_level=AccessLevel.PUBLIC,
            subject=str(claims.get("email")),
        )
        await self._send_html(
            send, 200, _render_chat_page(tenant.slug, session_token=session_token)
        )

    async def _send_html(
        self, send: Callable[[dict[str, Any]], Any], status: int, html: str
    ) -> None:
        body = html.encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async def _handle_static_widget_js(
        self, send: Callable[[dict[str, Any]], Any], headers: dict[str, str]
    ) -> None:
        """Serves the widget embed script bundle.

        Served when the tenant enables the embeddable snippet OR exposes a chat page
        (``public``/``private``) - the self-hosted chat page at ``https://{slug}.confessa.by/``
        loads the same bundle via ``<script src="/widget/v1.js">``.
        """
        tenant = await self._resolve_tenant_from_host(headers)
        page_active = tenant is not None and tenant.widget_page_mode in ("public", "private")
        if (
            tenant is None
            or not tenant.is_active
            or not (tenant.widget_snippet_enabled or page_active)
        ):
            await self._send_json(send, 403, {"error": "Widget snippet is not enabled"})
            return
        bundle, _ = _widget_bundle()
        if bundle is not None:
            content = bundle
            # Revalidate on every load: a stable URL must never pin an old bundle after a release.
            cache_control = b"no-cache"
        else:
            logger.error("Widget bundle missing at %s; serving the error stub", _WIDGET_DIST)
            content = (
                b"/* Enterprise RAG Widget v1: bundle missing */\n"
                b"console.error('RAG Widget bundle is not built (apps/widget/dist missing)');"
            )
            cache_control = b"no-store"

        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/javascript; charset=utf-8"),
                    (b"cache-control", cache_control),
                ],
            }
        )
        await send({"type": "http.response.body", "body": content, "more_body": False})

    async def _read_body(self, receive: Callable[[], Any]) -> bytes:
        chunks: list[bytes] = []
        while True:
            msg = await receive()
            if msg["type"] == "http.request":
                chunks.append(msg.get("body", b""))
                if not msg.get("more_body", False):
                    break
        return b"".join(chunks)

    async def _send_json(
        self,
        send: Callable[[dict[str, Any]], Any],
        status: int,
        data: dict[str, Any],
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        resp_headers = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        if headers:
            for k, v in headers:
                resp_headers.append((k.encode("latin1"), v.encode("latin1")))

        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": resp_headers,
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})


def _build_widget_generation_pipeline(settings: Settings) -> GenerationPipeline:
    """Builds the RAG generation pipeline for the production widget composition root.

    Retrieval runs under the user-retrieval role (``POSTGRES_APP_DSN``, NOBYPASSRLS) when
    configured, falling back to the admin DSN only if the RLS-scoped DSN is unset (mirrors the
    live-evaluation wiring in ``tests/eval_ragas``). The heavy BGE-M3 embedder and FlashRank
    reranker load lazily on first use, so building the pipeline at import time opens no
    connection and downloads no model.
    """
    retrieval_dsn = settings.postgres_app_dsn or settings.postgres_dsn
    session_factory = build_rls_session_factory(retrieval_dsn)
    embedder = BgeM3Embedder(
        model_name=settings.embedding_model, batch_size=settings.embedding_batch_size
    )
    search_pipeline = build_search_pipeline(session_factory, embedder, settings)
    pipeline = build_generation_pipeline(search_pipeline, settings=settings)
    logger.warning(
        "widget pipeline ready: trace_sink=%s langfuse_host=%s langfuse_configured=%s",
        type(pipeline.trace_sink).__name__,
        settings.langfuse_host,
        bool(settings.langfuse_public_key and settings.langfuse_secret_key),
    )
    return pipeline


def _build_tenant_resolver(settings: Settings) -> SqlAlchemyTenantResolver:
    """Builds the DB-backed tenant resolver for the production composition root.

    Wired with the privileged connection (``settings.postgres_dsn`` - the admin/service_role
    role with BYPASSRLS), NOT the ``app_user`` pool: the ``tenants`` RLS policy only allows
    ``SELECT WHERE id = app.current_tenant_id``, so a slug lookup cannot run under ``app_user``
    before any tenant context exists (see ``rag_core.tenancy.resolver``). The SQLAlchemy engine
    is lazy, so importing this module never opens a connection.
    """
    return SqlAlchemyTenantResolver(build_session_factory(settings.postgres_dsn))


_settings = Settings()
app = WidgetAPIApp(
    settings=_settings,
    generation_pipeline=_build_widget_generation_pipeline(_settings),
    tenant_resolver=_build_tenant_resolver(_settings),
)
