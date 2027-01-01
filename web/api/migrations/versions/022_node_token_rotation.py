"""Node token rotation.

Revision ID: 022
Revises: 021
Create Date: 2027-01-01

``rotated_at`` is set on a token when it is replaced and ``expires_at`` when its
successor is first used,
``rotated_from`` holds the replaced token's hash on its successor, and
``reuse_reported_at`` limits how often use of an expired token is audited.
"""

from alembic import op

revision = "022"
down_revision = "021"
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
    # A successor nobody used would stay valid with nothing linking it to its node's token.
    op.execute("DELETE FROM ck.node_tokens WHERE rotated_from IS NOT NULL AND last_used_at = 0")
    op.execute("""
        ALTER TABLE ck.node_tokens
            DROP COLUMN IF EXISTS expires_at,
            DROP COLUMN IF EXISTS rotated_from,
            DROP COLUMN IF EXISTS rotated_at,
            DROP COLUMN IF EXISTS reuse_reported_at
    """)
