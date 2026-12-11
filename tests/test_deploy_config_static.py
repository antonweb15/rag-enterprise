"""Static contract tests for the SaaS-cloud reverse proxy and compose config (no runtime needed).

Guards the deployment-review findings for commit ``c24ca1c`` (the "c24ca1c
modernization review" in drafts/deepseek-criticism.md):

- the per-tenant admin contour must NOT rely on the invalid ``*-admin.<domain>`` wildcard (a
  literal host with ``*`` inside a label never matches in Caddy); routing is done with a host
  suffix matcher inside the single ``*.<domain>`` wildcard block instead;
- the apex block (product login entry) must exist;
- the old ``confessa.odinapi.by`` domain must be gone from the shipped config;
- ``docker-compose.prod.yml`` must wire ``CADDY_DOMAIN`` / ``CADDY_ACME_EMAIL`` into Caddy.

These tests never start Caddy/Docker and always run in CI.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CADDYFILE = PROJECT_ROOT / "Caddyfile"
COMPOSE_PROD = PROJECT_ROOT / "docker-compose.prod.yml"
DEPLOY_WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "deploy-cloud.yml"


def _caddyfile() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


def _compose() -> str:
    return COMPOSE_PROD.read_text(encoding="utf-8")


def _deploy_workflow() -> str:
    return DEPLOY_WORKFLOW.read_text(encoding="utf-8")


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
    assert 'type="password"' not in landing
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


# --- Auto-deploy completeness guards ------------------------------------------------------------
# The cloud image (compose `pull`) carries the application, but files BIND-MOUNTED from the host
# (Caddyfile, apps/landing, the compose file itself) are NOT in the image. The deploy workflow must
# scp-sync them to the VPS, otherwise reverse-proxy / landing / topology edits never reach prod
# (this is exactly the regression where the apex landing page stayed stale). These static guards
# fail CI the moment a disk-mounted artifact stops being deployed - so the gap cannot reopen.

# Host-side bind-mount sources are not required to travel with the image because they are not
# persistent data volumes but server-managed state (secrets / caches); everything else MUST be
# synced by the deploy workflow.
_DEPLOY_EXEMPT_MOUNTS = frozenset({".env"})


def _compose_host_bind_mounts() -> set[str]:
    """Relative host paths bind-mounted into containers (``- ./path:/in/container[:ro]``)."""
    return {m.group(1) for m in re.finditer(r"-\s*\./([^:\s]+):", _compose())}


def test_deploy_workflow_runs_after_green_ci() -> None:
    text = _deploy_workflow()
    # Deploy is gated on a GREEN CI run so a broken commit never reaches prod.
    assert 'workflows: ["CI"]' in text
    assert "github.event.workflow_run.conclusion == 'success'" in text


def test_deploy_workflow_syncs_all_disk_mounted_infra_files() -> None:
    text = _deploy_workflow()
    # The compose file itself defines the stack and is bind-referenced on the VPS -> must be synced.
    assert "docker-compose.prod.yml" in text
    # EVERY host bind-mount declared in compose must be shipped by the deploy's scp step; a new
    # mount added without wiring it into the deploy will fail here (prevents silent prod drift).
    synced = text
    for host_path in _compose_host_bind_mounts():
        if host_path in _DEPLOY_EXEMPT_MOUNTS:
            continue
        assert host_path in synced, (
            f"compose bind-mounts './{host_path}' but deploy-cloud.yml does not sync it "
            "to the VPS; add it to the scp `source:` list or the change will never reach "
            "production."
        )


def test_deploy_workflow_force_recreates_caddy_to_reload_config() -> None:
    # A plain `up -d` leaves an unchanged caddy container running with the stale bind-mount view;
    # force-recreating it makes the freshly synced Caddyfile / landing take effect.
    # Moved from the workflow into scripts/_deploy_lib.sh (used by deploy.sh and rollback.sh).
    lib = (PROJECT_ROOT / "scripts" / "_deploy_lib.sh").read_text(encoding="utf-8")
    assert "--force-recreate caddy" in lib
    assert "./scripts/deploy.sh" in _deploy_workflow()


ROOT = PROJECT_ROOT


def test_prod_compose_has_no_floating_image_default() -> None:
    text = (ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "cloud-latest}" not in text
    assert "${CLOUD_IMAGE:?" in text


def test_deploy_and_rollback_scripts_exist_and_executable() -> None:
    for name in ("deploy.sh", "rollback.sh"):
        script = ROOT / "scripts" / name
        assert script.is_file(), name
        assert os.access(script, os.X_OK), f"{name} is not executable"
    assert (ROOT / "scripts" / "_deploy_lib.sh").is_file()


def test_deploy_workflow_uses_deploy_script_and_syncs_it() -> None:
    text = _deploy_workflow()
    assert './scripts/deploy.sh "${{ steps.img.outputs.sha }}"' in text
    assert "scripts/rollback.sh" in text and "scripts/_deploy_lib.sh" in text


def test_private_ops_dirs_are_gitignored() -> None:
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for rule in ("/ops/private/", "/drafts/", "/.deploy/", ".env.*", "!.env.example"):
        assert rule in text.splitlines(), rule
