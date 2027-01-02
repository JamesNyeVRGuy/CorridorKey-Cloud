"""Shared test helpers for creating Postgres-backed organizations."""

from __future__ import annotations

from web.api.auth import UserContext
from web.api.orgs import Org, OrgStore


def create_user_with_org(
    org_store: OrgStore,
    user_id: str,
    email: str | None = None,
    *,
    tier: str = "member",
    org_name: str | None = None,
    personal: bool = False,
) -> tuple[UserContext, Org]:
    """Create an org owned by *user_id* and return ``(UserContext, Org)``."""
    resolved_email = email or f"{user_id}@example.test"
    if personal:
        org = org_store.ensure_personal_org(user_id, resolved_email)
    else:
        org = org_store.create_org(org_name or f"{user_id}'s Studio", user_id)
    user = UserContext(user_id=user_id, email=resolved_email, tier=tier)
    return user, org
