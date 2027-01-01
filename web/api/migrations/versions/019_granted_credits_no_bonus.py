"""Separate admin-granted credits from earned credits and stop multiplying free credits.

Revision ID: 019
Revises: 018
Create Date: 2026-12-31

Adds ``granted_seconds`` (default 0) to ``ck.gpu_credits`` for admin grants
that count 1:1 for their own org. Existing ``free_seconds`` (and the same
portion of ``contributed_seconds``) are multiplied by ``CK_CREDIT_RATIO``
(default 2.0; skipped when 0) so nobody loses available hours once free
credits stop receiving the earn-to-use multiplier. Past admin grants cannot
be distinguished from node-earned hours everywhere and stay as earned.
"""

import math
import os

from alembic import op

revision = "019"
down_revision = "018"
branch_labels = None
depends_on = None


def _configured_ratio() -> float:
    raw = os.environ.get("CK_CREDIT_RATIO", "2.0").strip()
    try:
        value = float(raw) if raw else 2.0
    except ValueError:
        return 2.0
    return value if math.isfinite(value) and value >= 0 else 2.0


def upgrade() -> None:
    op.execute(
        "ALTER TABLE ck.gpu_credits ADD COLUMN IF NOT EXISTS granted_seconds DOUBLE PRECISION NOT NULL DEFAULT 0"
    )
    ratio = _configured_ratio()
    if ratio > 0 and ratio != 1.0:
        op.execute(
            f"""
            UPDATE ck.gpu_credits
            SET contributed_seconds = contributed_seconds
                    + LEAST(free_seconds, GREATEST(0, contributed_seconds)) * ({ratio} - 1),
                free_seconds = LEAST(free_seconds, GREATEST(0, contributed_seconds)) * {ratio}
            WHERE free_seconds > 0 AND contributed_seconds > 0
            """
        )


def downgrade() -> None:
    ratio = _configured_ratio()
    if ratio > 0 and ratio != 1.0:
        # Divide both free_seconds and granted_seconds shares so dropping
        # granted_seconds keeps available hours equal under the pre-019 formula.
        op.execute(
            f"""
            UPDATE ck.gpu_credits
            SET contributed_seconds = contributed_seconds
                    - (
                        LEAST(free_seconds, GREATEST(0, contributed_seconds))
                        + LEAST(
                            granted_seconds,
                            GREATEST(0, contributed_seconds - LEAST(free_seconds, GREATEST(0, contributed_seconds)))
                        )
                    ) * (1 - 1.0 / {ratio}),
                free_seconds = LEAST(free_seconds, GREATEST(0, contributed_seconds)) / {ratio}
            WHERE (free_seconds > 0 OR granted_seconds > 0) AND contributed_seconds > 0
            """
        )
    op.execute("ALTER TABLE ck.gpu_credits DROP COLUMN IF EXISTS granted_seconds")
