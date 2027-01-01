"""Hash node tokens at rest and record their client address.

Revision ID: 021
Revises: 020
Create Date: 2027-01-01

Replaces the raw ``token`` column with ``token_hash`` (SHA-256 hex, the new
primary key) and ``token_preview`` (first 8 characters). Existing tokens keep
working: nodes send the same token and the server hashes it.

Also adds ``last_ip``, ``last_ip_changed_at`` and ``ip_reported_at`` for
new-address alerts.

The raw tokens cannot be recovered afterwards, so this cannot be downgraded
while any token exists.
"""

from alembic import op

revision = "021"
down_revision = "020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE ck.node_tokens
            ADD COLUMN token_hash TEXT,
            ADD COLUMN token_preview TEXT NOT NULL DEFAULT '',
            ADD COLUMN last_ip TEXT,
            ADD COLUMN last_ip_changed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            ADD COLUMN ip_reported_at DOUBLE PRECISION NOT NULL DEFAULT 0
    """)
    op.execute("""
        UPDATE ck.node_tokens
        SET token_hash = encode(sha256(convert_to(token, 'UTF8')), 'hex'),
            token_preview = left(token, 8)
    """)
    # Dropping the column also drops its primary key and the partial index on it.
    op.execute("ALTER TABLE ck.node_tokens DROP COLUMN token")
    op.execute("ALTER TABLE ck.node_tokens ADD CONSTRAINT node_tokens_pkey PRIMARY KEY (token_hash)")
    # DROP COLUMN only hides the values. A USING clause forces a table rewrite,
    # which removes the raw tokens (and the dead rows left by the UPDATE) from disk.
    op.execute("ALTER TABLE ck.node_tokens ALTER COLUMN token_preview TYPE TEXT USING token_preview || ''")

    # Revision 004 left its source blob behind, keyed by raw token. Empty it but
    # keep the key (and updated_at): the legacy state import treats a present key
    # as "this database has token data" and will not restore revoked tokens.
    op.execute("UPDATE ck.settings SET value = '{}'::jsonb WHERE key = 'node_tokens'")


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM ck.node_tokens) THEN
                RAISE EXCEPTION 'Cannot downgrade: node tokens are stored as hashes and the raw values are gone';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE ck.node_tokens ADD COLUMN token TEXT NOT NULL")
    op.execute("""
        ALTER TABLE ck.node_tokens
            DROP COLUMN token_hash,
            DROP COLUMN token_preview,
            DROP COLUMN last_ip,
            DROP COLUMN last_ip_changed_at,
            DROP COLUMN ip_reported_at
    """)
    op.execute("ALTER TABLE ck.node_tokens ADD CONSTRAINT node_tokens_pkey PRIMARY KEY (token)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_ck_node_tokens_active ON ck.node_tokens (token) WHERE revoked = FALSE")
