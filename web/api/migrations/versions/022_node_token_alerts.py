"""Remember the addresses of each node token and hold its open alert.

Revision ID: 022
Revises: 021
Create Date: 2027-01-01

``known_ips`` maps an address to the last time it was used. It starts with
``last_ip`` so the upgrade itself alerts nobody. ``alert`` is the open
new-address alert (NULL when there is none) and ``alert_emailed_at`` limits
the mail to one a day.
"""

import ipaddress
import json

import sqlalchemy as sa
from alembic import op

revision = "022"
down_revision = "021"
branch_labels = None
depends_on = None


def _address_key(ip: str) -> str:
    """Same form as node_tokens.address_key at this revision."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if address.version == 6:
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((int(address), 64), strict=False))
    return str(address)


def upgrade() -> None:
    op.execute("""
        ALTER TABLE ck.node_tokens
            ADD COLUMN known_ips JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN alert JSONB,
            ADD COLUMN alert_emailed_at DOUBLE PRECISION NOT NULL DEFAULT 0
    """)
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT token_hash, last_ip, last_used_at FROM ck.node_tokens WHERE last_ip IS NOT NULL")
    ).fetchall()
    for token_hash, last_ip, last_used_at in rows:
        conn.execute(
            sa.text("UPDATE ck.node_tokens SET known_ips = CAST(:known AS jsonb) WHERE token_hash = :hash"),
            {"known": json.dumps({_address_key(last_ip): last_used_at}), "hash": token_hash},
        )
    op.execute("CREATE INDEX idx_ck_node_tokens_created_by ON ck.node_tokens (created_by)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ck.idx_ck_node_tokens_created_by")
    op.execute("""
        ALTER TABLE ck.node_tokens
            DROP COLUMN known_ips,
            DROP COLUMN alert,
            DROP COLUMN alert_emailed_at
    """)
