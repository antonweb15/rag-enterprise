"""widget addressing columns on tenants (snippet toggle + chat-page mode + allowlists)

Adds the two independent widget entities described in services.api.widget_app:
  * widget_snippet_enabled - site snippet (/widget/v1.js) on/off (default off);
  * widget_page_mode        - chat page mode: disabled | public | private (default disabled);
  * widget_allowed_emails / widget_allowed_domains - private-mode magic-link allowlists.

Additive-only, safe defaults (snippet off, page disabled) so existing tenants stay closed.

Revision ID: 0011_widget_addressing
Revises: 0010_backoffice_rls
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0011_widget_addressing"
down_revision: str | None = "0010_backoffice_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE tenants
        ADD COLUMN IF NOT EXISTS widget_snippet_enabled BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN IF NOT EXISTS widget_page_mode TEXT NOT NULL DEFAULT 'disabled'
            CHECK (widget_page_mode IN ('disabled', 'public', 'private')),
        ADD COLUMN IF NOT EXISTS widget_allowed_emails JSONB NOT NULL DEFAULT '[]'::jsonb,
        ADD COLUMN IF NOT EXISTS widget_allowed_domains JSONB NOT NULL DEFAULT '[]'::jsonb;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE tenants
        DROP COLUMN IF EXISTS widget_allowed_domains,
        DROP COLUMN IF EXISTS widget_allowed_emails,
        DROP COLUMN IF EXISTS widget_page_mode,
        DROP COLUMN IF EXISTS widget_snippet_enabled;
    """)
