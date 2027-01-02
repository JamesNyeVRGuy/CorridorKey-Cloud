"""Every stack must set the database passwords of its service roles on first start."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]


class _Loader(yaml.SafeLoader):
    """Accepts Compose tags such as ``!override``."""


_Loader.add_multi_constructor("!", lambda loader, _suffix, node: None)

STACKS = sorted([*ROOT.glob("deploy/docker-compose*.yml"), *ROOT.glob("develop/compose*.yaml")])


@pytest.mark.parametrize("path", STACKS, ids=lambda p: p.name)
def test_database_service_sets_role_passwords(path):
    services = (yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader) or {}).get("services") or {}
    for name, service in services.items():
        mounts = [str(v) for v in (service or {}).get("volumes") or []]
        if any("init-db.sql" in m for m in mounts):
            assert any("init-passwords.sh:/docker-entrypoint-initdb.d/" in m for m in mounts), name
