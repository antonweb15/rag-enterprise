"""Static contract tests for the SaaS-cloud reverse proxy and compose config (no runtime needed).

Guards the deployment-review findings for commit ``c24ca1c`` (the "c24ca1c
modernization review" in deepseek-criticism.md):

- the per-tenant admin contour must NOT rely on the invalid ``*-admin.<domain>`` wildcard (a
  literal host with ``*`` inside a label never matches in Caddy); routing is done with a host
  suffix matcher inside the single ``*.<domain>`` wildcard block instead;
- the apex block (product login entry) must exist;
- the old ``confessa.odinapi.by`` domain must be gone from the shipped config;
- ``docker-compose.prod.yml`` must wire ``CADDY_DOMAIN`` / ``CADDY_ACME_EMAIL`` into Caddy.

These tests never start Caddy/Docker and always run in CI.
"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CADDYFILE = PROJECT_ROOT / "Caddyfile"
COMPOSE_PROD = PROJECT_ROOT / "docker-compose.prod.yml"


def _caddyfile() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


def _compose() -> str:
    return COMPOSE_PROD.read_text(encoding="utf-8")


def test_caddyfile_apex_serves_static_title_page() -> None:
    text = _caddyfile()
    # Variant A: the bare apex ({$CADDY_DOMAIN...}) serves a STATIC title page (file_server),
    # NOT a login form and NOT admin-api. Admin login lives on {tenant}-admin.<domain> only.
    assert "{$CADDY_DOMAIN:confessa.by} {" in text
    assert "root * /srv/landing" in text
    assert "file_server" in text


def test_compose_mounts_apex_landing_dir() -> None:
    assert "./apps/landing:/srv/landing:ro" in _compose()


def test_apex_landing_page_is_static_and_noindex() -> None:
    landing = (PROJECT_ROOT / "apps" / "landing" / "index.html").read_text(encoding="utf-8")
    robots = (PROJECT_ROOT / "apps" / "landing" / "robots.txt").read_text(encoding="utf-8")
    # No login form on the apex title page (no password input, no admin form action).
    assert "type=\"password\"" not in landing
    assert "<form" not in landing
    # Marked noindex and points at the brand/landing site.
    assert "noindex" in landing
    assert "odinapi.by" in landing
    # robots.txt disallows crawling.
    assert "Disallow: /" in robots


def test_caddyfile_has_no_invalid_admin_wildcard() -> None:
    text = _caddyfile()
    # `*-admin.<domain>` is NOT a valid Caddy wildcard (the `*` is inside a label) and would never
    # match a real request, silently killing the tenant admin contour. It must not appear as a
    # site-block / host-matcher pattern. (The CEL expression `endsWith('-admin.<domain>')` is used.)
    assert "*-admin." not in text


def test_caddyfile_routes_admin_contour_via_expression_matcher() -> None:
    text = _caddyfile()
    # Single wildcard block covers both widget and admin; admin is selected by a host-suffix match.
    assert "*.{$CADDY_DOMAIN:confessa.by} {" in text
    assert "endsWith('-admin.{$CADDY_DOMAIN:confessa.by}')" in text
    assert "reverse_proxy widget-api:8002" in text
    assert "reverse_proxy admin-api:8001" in text


def test_caddyfile_has_acme_email() -> None:
    assert "email {$CADDY_ACME_EMAIL:admin@confessa.by}" in _caddyfile()


def test_caddyfile_redirects_www_to_apex() -> None:
    text = _caddyfile()
    assert "www.{$CADDY_DOMAIN:confessa.by} {" in text


def test_old_domain_is_gone_from_shipped_config() -> None:
    assert "confessa.odinapi.by" not in _caddyfile()
    assert "confessa.odinapi.by" not in _compose()


def test_compose_wires_caddy_domain_and_acme_email() -> None:
    text = _compose()
    assert "CADDY_DOMAIN: ${CADDY_DOMAIN:-confessa.by}" in text
    assert "CADDY_ACME_EMAIL: ${CADDY_ACME_EMAIL:-admin@confessa.by}" in text
