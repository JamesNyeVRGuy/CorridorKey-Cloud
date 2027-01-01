"""Add daily usage totals and mark free credits.

Revision ID: 017
Revises: 016
Create Date: 2026-12-31

``ck.usage_daily`` keeps GPU-seconds per UTC day, kind and org, so admins can
see how many hours are granted and used over time. ``ck.gpu_credits`` gets
``free_seconds``: the part of ``contributed_seconds`` the site gave away
(monthly and starter credits). An owner shares that part across all orgs they
own, while hours earned by a node stay with the org that earned them.

Monthly grants are backfilled from the ``ck.credit_grants`` ledger. Earlier
starter credits and usage were never dated, so they cannot be backfilled.
"""

from alembic import op

revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS ck.usage_daily (
            day DATE NOT NULL,
            kind TEXT NOT NULL,
            org_id TEXT NOT NULL DEFAULT '',
            seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
            events BIGINT NOT NULL DEFAULT 0,
            PRIMARY KEY (day, kind, org_id)
        )
    """)
    op.execute("ALTER TABLE ck.gpu_credits ADD COLUMN IF NOT EXISTS free_seconds DOUBLE PRECISION NOT NULL DEFAULT 0")
    op.execute("""
        UPDATE ck.gpu_credits c SET free_seconds = LEAST(g.seconds, c.contributed_seconds)
        FROM (SELECT org_id, SUM(seconds) AS seconds FROM ck.credit_grants GROUP BY org_id) g
        WHERE g.org_id = c.org_id
    """)
    op.execute("""
        INSERT INTO ck.usage_daily (day, kind, org_id, seconds, events)
        SELECT (granted_at AT TIME ZONE 'UTC')::date, 'monthly', org_id, SUM(seconds), COUNT(*)
        FROM ck.credit_grants WHERE grant_type = 'monthly' GROUP BY 1, 3
        ON CONFLICT (day, kind, org_id) DO NOTHING
    """)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'postgres') THEN
                EXECUTE 'GRANT ALL ON TABLE ck.usage_daily TO postgres';
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE ck.gpu_credits DROP COLUMN IF EXISTS free_seconds")
    op.execute("DROP TABLE IF EXISTS ck.usage_daily")
