"""Add soft-delete column to ck.orgs.

Revision ID: 018
Revises: 017
Create Date: 2026-12-31

Deleted team orgs keep their row (with ``deleted_at`` set) for
``CK_ORG_DELETE_GRACE_DAYS`` days so they can be restored before their clips
are removed and their credits are settled.

Stop all old API replicas before upgrading so no running replica ignores
``deleted_at`` or hard-deletes rows.
"""

from alembic import op

revision = "018"
down_revision = "017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE ck.orgs ADD COLUMN IF NOT EXISTS deleted_at DOUBLE PRECISION")
    op.execute("CREATE INDEX IF NOT EXISTS idx_ck_orgs_deleted_at ON ck.orgs (deleted_at) WHERE deleted_at IS NOT NULL")


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM ck.orgs WHERE deleted_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Refusing revision 018 downgrade: soft-deleted organizations would be restored';
            END IF;
        END $$
    """)
    op.execute("DROP INDEX IF EXISTS ck.idx_ck_orgs_deleted_at")
    op.execute("ALTER TABLE ck.orgs DROP COLUMN IF EXISTS deleted_at")
