"""Add cache_runs table (CKC-62).

Revision ID: 016
Revises: 015
Create Date: 2026-12-23

History of preview cache sweeps and clip retention runs, shared by all API
replicas. The application keeps the newest 200 rows per job type.
"""

from alembic import op

revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS ck.cache_runs (
            id TEXT PRIMARY KEY,
            job TEXT NOT NULL,
            started_at DOUBLE PRECISION NOT NULL,
            record JSONB NOT NULL
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_ck_cache_runs_job ON ck.cache_runs (job, started_at DESC)")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'postgres') THEN
                EXECUTE 'GRANT ALL ON TABLE ck.cache_runs TO postgres';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ck.cache_runs")
