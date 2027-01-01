"""Add a per-user cut-off that refuses access tokens issued before it.

Revision ID: 020
Revises: 019
Create Date: 2027-01-01

``tokens_valid_after`` is set on a password change or reset;
``kept_session_id`` names the one session that survives it. NULL means no
cut-off, so the upgrade signs nobody out.
"""

from alembic import op

revision = "020"
down_revision = "019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE ck.users
          ADD COLUMN IF NOT EXISTS tokens_valid_after DOUBLE PRECISION,
          ADD COLUMN IF NOT EXISTS kept_session_id TEXT
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE ck.users DROP COLUMN IF EXISTS tokens_valid_after, DROP COLUMN IF EXISTS kept_session_id")
