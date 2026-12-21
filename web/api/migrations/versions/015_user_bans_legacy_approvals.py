"""Ban columns on ck.users and the legacy approval snapshot table (auth v2).

Revision ID: 015
Revises: 014
Create Date: 2026-12-21

These used to be created by ``UserStore._ensure_migrated`` on the application
connection, which needs table ownership (it failed on stacks where CK_DATABASE_URL
is the ``postgres`` role) and took an ACCESS EXCLUSIVE lock on ck.users at every
boot. DDL now lives here and runs as CK_MIGRATION_URL; the application only
does DML.

``ck.users`` is created here too (IF NOT EXISTS) for databases that never ran
init-db.sql. Ban columns are nullable: NULL or 0 means "not banned".
"""

from alembic import op

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS ck.users (
            user_id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            tier TEXT NOT NULL DEFAULT 'pending',
            name TEXT NOT NULL DEFAULT '',
            company TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT '',
            use_case TEXT NOT NULL DEFAULT '',
            signed_up_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            approved_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            approved_by TEXT NOT NULL DEFAULT ''
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_ck_users_email ON ck.users (email)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_ck_users_tier ON ck.users (tier)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_ck_users_email_lower ON ck.users (lower(email))")
    op.execute("""
        ALTER TABLE ck.users
            ADD COLUMN IF NOT EXISTS banned_at DOUBLE PRECISION,
            ADD COLUMN IF NOT EXISTS banned_by TEXT,
            ADD COLUMN IF NOT EXISTS ban_reason TEXT
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS ck.legacy_user_approvals (
            user_id TEXT PRIMARY KEY,
            email TEXT,
            legacy_tier TEXT,
            signed_up_at DOUBLE PRECISION,
            approved_at DOUBLE PRECISION,
            approved_by TEXT,
            migrated_at DOUBLE PRECISION
        )
    """)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'postgres') THEN
                GRANT ALL PRIVILEGES ON ck.users TO postgres;
                GRANT ALL PRIVILEGES ON ck.legacy_user_approvals TO postgres;
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ck.legacy_user_approvals")
    op.execute("DROP INDEX IF EXISTS ck.idx_ck_users_email_lower")
    op.execute("""
        ALTER TABLE ck.users
            DROP COLUMN IF EXISTS banned_at,
            DROP COLUMN IF EXISTS banned_by,
            DROP COLUMN IF EXISTS ban_reason
    """)
