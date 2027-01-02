"""Shared pytest configuration and fixtures for CorridorKey tests."""

import pytest
import torch

from tests._memory_storage import MemoryStorage

# These copy AUTH_ENABLED from web.api.auth when they are first imported. Import them
# before any test turns sign-in on, or the copy stays on for every later test.
from web.api import credit_guard, ip_allowlist, org_isolation, storage_quota, tier_guard, tier_limits  # noqa: F401
from web.api.routes import auth, nodes_mgmt, orgs  # noqa: F401


def _has_gpu():
    """Check if any GPU backend (CUDA or MPS) is available."""
    if torch.cuda.is_available():
        return True
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return True

    return False


def pytest_collection_modifyitems(config, items):
    """Auto-skip GPU tests when hardware is unavailable."""
    if not _has_gpu():
        skip_gpu = pytest.mark.skip(reason="No GPU available (neither CUDA nor MPS)")
        for item in items:
            if "gpu" in item.keywords:
                item.add_marker(skip_gpu)


@pytest.fixture(autouse=True)
def memory_storage(monkeypatch):
    """Give every test a fresh in-memory storage backend instead of Postgres."""
    from web.api import database

    storage = MemoryStorage()
    monkeypatch.setattr(database, "_backend", storage)
    return storage
