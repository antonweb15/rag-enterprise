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


# --- post-migration (Supabase -> self-hosted postgres-pgvector) regression guards -------------


def test_prod_compose_has_no_stale_supabase_wiring() -> None:
    # The DB is self-hosted now. Historical references are fine (they explain WHY things look the
    # way they do), but anything presenting Supabase as the live DB is misinformation for whoever
    # reads this file in six months - and `enable_ipv6` existed only for its IPv6-only DSN.
    allowed = (
        "former Supabase",
        "SUPABASE_TO_LOCAL_PG.md",
        "replaces managed Supabase",
        "migrate_from_supabase.sh",
        "managed\n",  # line wrap of the TODO note below
        "Supabase direct DSN (IPv6-ONLY)",
    )
    stale = [
        line
        for line in _compose().splitlines()
        if "Supabase" in line and not any(a.strip() in line for a in allowed)
    ]
    assert not stale, f"stale Supabase wiring in docker-compose.prod.yml: {stale}"
    if "enable_ipv6" in _compose():
        assert "TODO(next-window)" in _compose(), (
            "enable_ipv6 was only needed for the IPv6-only Supabase DSN; keep the removal TODO "
            "next to it or drop the key in a maintenance window"
        )


def test_prod_compose_bounds_cpu_of_db_and_worker() -> None:
    # On a 4-core VPS a heavy indexing run must not starve the DB (or vice versa) and take
    # admin/widget down with it. compose v2 non-swarm honours the short `cpus:` form only.
    text = _compose()
    assert "cpus: ${PG_CPUS:-" in text
    assert "cpus: ${INGEST_WORKER_CPUS:-" in text
    # torch sizes its thread pools by the HOST core count and would thrash against the quota.
    assert "OMP_NUM_THREADS" in text and "TORCH_NUM_THREADS" in text


def test_deploy_workflow_pins_third_party_action_by_sha() -> None:
    text = _deploy_workflow()
    assert "action-send-mail@v3" not in text, "mutable tag: pin the action to a full commit SHA"
    assert re.search(r"action-send-mail@[0-9a-f]{40}", text), "action must be pinned by SHA"


def test_deploy_workflow_asserts_notify_config_and_reports_cancelled() -> None:
    text = _deploy_workflow()
    # Missing notification secrets must fail loudly instead of silently sending nothing.
    assert "DEPLOY_NOTIFY_TO is not" in text or "missing secrets" in text
    # A cancelled run (concurrency.cancel-in-progress) is not a failure.
    assert "'CANCELLED'" in text


def test_deploy_email_mirrors_the_smtp_smoke_and_subject_has_no_sha() -> None:
    text = _deploy_workflow()
    # The subject must be a bare "Deploy SUCCESS" (computed from the job result) - the raw commit
    # SHA used to be appended after the status and cluttered the subject line.
    assert 'echo "subject=Deploy ${STATUS}"' in text
    assert "- ${{ github.event.workflow_run.head_sha }}" not in text
    # The deploy alert reuses the SAME visual language as the live SMTP smoke test
    # (tests/test_live_email.py): a green checkmark hero and a "Success" badge.
    assert "&#9989;" in text
    assert "Success &#127881;" in text
    assert "html_body: ${{ steps.email.outputs.html }}" in text


def test_runbook_matches_the_self_hosted_db_reality() -> None:
    text = (ROOT / "docs" / "ops" / "RUNBOOK.md").read_text(encoding="utf-8")
    assert "DB — managed Supabase" not in text
    # Retention numbers rot: the runbook must point at the code instead of hardcoding them.
    assert "KEEP_DUMPS`=5" not in text and "last 5, `KEEP_DUMPS`" not in text
    assert "scripts/_deploy_lib.sh" in text
    # Losing managed PITR is the single most important operational consequence of the migration.
    assert "no managed point-in-time recovery" in text


def test_cutover_runs_an_automatic_post_switch_smoke() -> None:
    text = (ROOT / "scripts" / "migrate_from_supabase.sh").read_text(encoding="utf-8")
    cutover = text.split("cutover() {", 1)[1]
    assert "wait_healthy" in cutover
    # "containers are healthy" says nothing about a half-migrated DB: self-check right after the
    # riskiest step, with the rollback command in the failure message.
    assert "verify_local" in cutover
    assert ".env.bak-" in cutover and "rollback.sh" in cutover
    # The app_user password must never reach argv (`ps aux` / pg_stat_activity).
    assert "psql -q" in text and '-c "ALTER ROLE app_user' not in text


def test_db_health_check_script_exists_and_is_wired() -> None:
    script = ROOT / "scripts" / "db_health_check.sh"
    assert script.is_file() and os.access(script, os.X_OK)
    text = script.read_text(encoding="utf-8")
    # Disk / RAM / DB growth, and above all the age of the last dump: a silently broken backup is
    # worse than a full disk. Reuses the product SMTP path, with an anti-spam cooldown.
    for marker in (
        "df -P",
        "MemAvailable",
        "pg_database_size",
        "child_chunks",
        "BACKUP_AGE_H_MAX",
        "ALERT_COOLDOWN_H",
        "rag_core.notifications.email",
    ):
        assert marker in text, marker


def test_deploy_prepares_target_dir_before_the_sync_step() -> None:
    # The sync untars straight into /opt/rag: a root-owned subdir (or a missing one) kills the
    # step ~10 s in and the deploy never runs. The preparation must come BEFORE the sync.
    text = _deploy_workflow()
    prepare = text.find("Prepare /opt/rag for the file sync")
    sync = text.find("Sync disk-mounted infra files to the VPS")
    assert prepare != -1, "no step preparing /opt/rag before the file sync"
    assert prepare < sync, "the /opt/rag preparation must run before the file sync"
    assert "mkdir -p /opt/rag/scripts" in text
    # ... and it must fail loudly on a full disk, instead of letting tar die with a cryptic error.
    assert "only ${free}G free on /opt/rag" in text


def test_deploy_syncs_with_native_tar_over_ssh() -> None:
    # A third-party scp action swallowed the real error ("exit code 1" and nothing else) and cost
    # three blind debugging rounds. Keep the sync native so tar prints what actually went wrong.
    text = _deploy_workflow()
    assert "scp-action" not in text, "the file sync must not go back to the opaque scp action"
    assert "tar czf -" in text and "tar xzvf -" in text
    assert "ssh-keyscan" in text, "host keys must be pinned instead of trusting on first use"


def test_every_synced_path_exists_in_the_repo() -> None:
    # tar aborts the whole archive on a missing path, so a renamed/removed file would break the
    # deploy at the sync step. Catch the rename here, in CI, not on the VPS.
    block = _deploy_workflow().split("Sync disk-mounted infra files to the VPS", 1)[1]
    block = block.split("| ssh", 1)[0]
    paths = re.findall(r"^\s{12}([\w./-]+)\s*\\$", block, re.MULTILINE)
    assert len(paths) >= 8, f"could not parse the synced paths: {paths}"
    for path in paths:
        assert (PROJECT_ROOT / path).exists(), f"deploy syncs '{path}' but it is not in the repo"


def test_workflow_actions_are_not_on_the_retired_node20_runtime() -> None:
    # GitHub forces Node 20 actions onto Node 24 and will eventually break them; keep the pinned
    # majors ahead of that deprecation instead of waiting for a red deploy.
    minimum = {
        "actions/checkout": 7,
        "actions/setup-node": 7,
        "actions/setup-python": 7,
        "actions/upload-artifact": 7,
        "docker/build-push-action": 7,
        "docker/login-action": 4,
        "docker/setup-buildx-action": 4,
    }
    for workflow in (PROJECT_ROOT / ".github" / "workflows").glob("*.yml"):
        text = workflow.read_text(encoding="utf-8")
        for action, major in minimum.items():
            for found in re.findall(rf"{re.escape(action)}@v(\d+)", text):
                assert int(found) >= major, f"{workflow.name}: {action}@v{found} < v{major}"


def test_deploy_workflow_ships_cron_scripts_to_the_vps() -> None:
    # Backup and DB-health run from cron ON the VPS: if the deploy does not sync them, prod keeps
    # executing a stale copy forever and the fix never arrives where it matters.
    text = _deploy_workflow()
    for name in ("scripts/db_backup.sh", "scripts/db_health_check.sh"):
        assert name in text, name
