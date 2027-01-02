"""Add credit_settlements ledger table (CKC-148).

Revision ID: 023
Revises: 022
Create Date: 2027-01-02

One row per settled charge id (a fresh uuid, never the 8-character job id).
Inserting the row and updating ck.gpu_credits and ck.usage_daily share one
transaction so a retried settlement can never charge an org or pay a node twice.

WARNING: ck:settlements in Redis must be empty before downgrading to 022.
Otherwise a charge that already settled in Postgres but was not yet removed
from Redis could be applied a second time after upgrading back to 023.
"""

from alembic import op

revision = "023"
down_revision = "022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS ck.credit_settlements (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            settled_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_ck_credit_settlements_settled_at ON ck.credit_settlements (settled_at)")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'postgres') THEN
                EXECUTE 'GRANT ALL ON TABLE ck.credit_settlements TO postgres';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ck.credit_settlements")
