"""Nodes share the site's version number: what they report and when Windows nodes update."""

from __future__ import annotations

import pytest

from web.node import agent, updater
from web.node.release_signing import ReleaseFile

ZIP = "corridorkey-node-nvidia-win-x64.zip"


@pytest.mark.parametrize(
    ("env_tag", "embedded", "commit", "expected"),
    [
        ("v2.0.0", {}, "abc123", "2.0.0"),  # Docker image of a release
        ("v2.1.0-beta.1", {}, "abc123", "2.1.0-beta.1"),
        ("", {"CK_BUILD_TAG": "node-v2.0.0"}, "", "2.0.0"),  # Windows build
        ("", {"CK_BUILD_TAG": "node-v0.0.48"}, "", "0.0.48"),
        ("", {}, "abc123", "abc123"),  # image built outside a release
        ("", {"CK_BUILD_COMMIT": "0123456789abcdef"}, "", "0123456789ab"),
    ],
)
def test_reported_version(monkeypatch, env_tag, embedded, commit, expected):
    monkeypatch.setenv("CK_BUILD_TAG", env_tag)
    monkeypatch.setenv("CK_BUILD_COMMIT", commit)
    monkeypatch.setattr(agent, "_EMBEDDED_VERSION", embedded)
    assert agent._get_local_version() == expected


@pytest.mark.parametrize(
    ("current", "published", "expected"),
    [
        ("node-v0.0.48", ["node-v0.0.47", "node-v0.0.48", "node-v2.0.0"], "node-v2.0.0"),
        ("node-v2.0.0", ["node-v0.0.48", "node-v2.0.0", "latest"], None),
        ("node-v2.9.0", ["node-v2.10.0", "node-v2.9.1"], "node-v2.10.0"),
        ("node-v0.0.48", ["node-v2.1.0-beta.1"], None),
    ],
)
def test_windows_node_update(monkeypatch, current, published, expected):
    import httpx

    tree = [{"type": "file", "path": f"{tag}/{ZIP}", "size": 1} for tag in published]
    monkeypatch.setenv("CK_BUILD_TAG", current)
    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(updater, "_gpu_variant", lambda: "nvidia")
    monkeypatch.setattr(updater, "_fetch_signed_entry", lambda *_: ReleaseFile(sha256="0" * 64, size=1))
    monkeypatch.setattr(
        httpx, "get", lambda url, **_: httpx.Response(200, json=tree, request=httpx.Request("GET", url))
    )
    update = updater.check_for_update()
    assert (update and update["tag"]) == expected
