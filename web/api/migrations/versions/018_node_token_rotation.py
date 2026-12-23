"""Node token rotation.

Revision ID: 018
Revises: 017
Create Date: 2026-12-23

``expires_at`` and ``rotated_at`` are set on a token when it is replaced,
``rotated_from`` holds the replaced token's hash on its successor, and
``reuse_reported_at`` limits how often use of an expired token is audited.
"""

from alembic import op

revision = "018"
down_revision = "017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE ck.node_tokens
            ADD COLUMN IF NOT EXISTS expires_at DOUBLE PRECISION,
            ADD COLUMN IF NOT EXISTS rotated_from TEXT,
            ADD COLUMN IF NOT EXISTS rotated_at DOUBLE PRECISION,
            ADD COLUMN IF NOT EXISTS reuse_reported_at DOUBLE PRECISION NOT NULL DEFAULT 0
    """)


def downgrade() -> None:
    # Without expires_at a replaced token would become valid again.
    op.execute("UPDATE ck.node_tokens SET revoked = TRUE WHERE expires_at IS NOT NULL")
    op.execute("""
        ALTER TABLE ck.node_tokens
            DROP COLUMN IF EXISTS expires_at,
            DROP COLUMN IF EXISTS rotated_from,
            DROP COLUMN IF EXISTS rotated_at,
            DROP COLUMN IF EXISTS reuse_reported_at
    """)
