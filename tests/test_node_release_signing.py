"""Node auto-update only installs signed releases whose archive matches the manifest."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest

from web.node import release_signing as rs
from web.node import updater

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl CLI needed to sign test manifests")

ASSET = "corridorkey-node-nvidia-win-x64.zip"


# --- Ed25519 against RFC 8032 section 7.1 vectors ---


def test_rfc8032_vectors():
    v1 = (
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    )
    v2 = (
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    )
    for pub, msg, sig in (v1, v2):
        pub_b, msg_b, sig_b = bytes.fromhex(pub), bytes.fromhex(msg), bytes.fromhex(sig)
        assert rs.ed25519_verify(pub_b, msg_b, sig_b)
        assert not rs.ed25519_verify(pub_b, msg_b + b"x", sig_b)
        bad = bytearray(sig_b)
        bad[0] ^= 1
        assert not rs.ed25519_verify(pub_b, msg_b, bytes(bad))
    # s >= L (malleability) and wrong lengths are refused
    pub, msg, sig = (bytes.fromhex(x) for x in v1)
    s = int.from_bytes(sig[32:], "little") + rs._Q
    assert not rs.ed25519_verify(pub, msg, sig[:32] + s.to_bytes(32, "little"))
    assert not rs.ed25519_verify(pub[:31], msg, sig)
    assert not rs.ed25519_verify(pub, msg, sig[:63])


# --- Signing helpers (the same openssl calls as the release workflow) ---


@pytest.fixture(scope="module")
def keypair(tmp_path_factory):
    d = tmp_path_factory.mktemp("key")
    key = d / "k.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(key)], check=True, capture_output=True)
    der = subprocess.run(
        ["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"], check=True, capture_output=True
    ).stdout
    return key, base64.b64encode(der[-32:]).decode()


def _sign(key, data: bytes, tmp_path) -> bytes:
    m = tmp_path / "m.json"
    m.write_bytes(data)
    sig = subprocess.run(
        ["openssl", "pkeyutl", "-sign", "-inkey", str(key), "-rawin", "-in", str(m)], check=True, capture_output=True
    ).stdout
    return base64.b64encode(sig)


def _manifest(tag="node-v0.0.50", files=None) -> bytes:
    files = files or {ASSET: {"sha256": "a" * 64, "size": 10}}
    return json.dumps({"format": 1, "tag": tag, "files": files}).encode()


def test_manifest_verifies(keypair, tmp_path):
    key, pub = keypair
    m = _manifest()
    files = rs.verify_manifest(m, _sign(key, m, tmp_path), expected_tag="node-v0.0.50", public_keys=(pub,))
    assert files[ASSET] == rs.ReleaseFile(sha256="a" * 64, size=10)


def test_manifest_rejects_tampering_wrong_key_and_replay(keypair, tmp_path):
    key, pub = keypair
    m = _manifest()
    sig = _sign(key, m, tmp_path)
    with pytest.raises(rs.ReleaseVerificationError, match="signature"):
        rs.verify_manifest(m.replace(b"a" * 64, b"b" * 64), sig, expected_tag="node-v0.0.50", public_keys=(pub,))
    with pytest.raises(rs.ReleaseVerificationError, match="signature"):
        rs.verify_manifest(m, sig, expected_tag="node-v0.0.50")  # the real built-in key didn't sign this
    with pytest.raises(rs.ReleaseVerificationError, match="not 'node-v0.0.99'"):
        rs.verify_manifest(m, sig, expected_tag="node-v0.0.99", public_keys=(pub,))
    with pytest.raises(rs.ReleaseVerificationError, match="base64"):
        rs.verify_manifest(m, b"%%%", expected_tag="node-v0.0.50", public_keys=(pub,))


@pytest.mark.parametrize(
    "entry",
    [{"sha256": "A" * 64, "size": 1}, {"sha256": "a" * 63, "size": 1}, {"sha256": "a" * 64, "size": 0}, "x"],
)
def test_manifest_rejects_bad_entries(keypair, tmp_path, entry):
    key, pub = keypair
    m = _manifest(files={ASSET: entry})
    with pytest.raises(rs.ReleaseVerificationError, match="bad manifest entry"):
        rs.verify_manifest(m, _sign(key, m, tmp_path), expected_tag="node-v0.0.50", public_keys=(pub,))


def test_built_in_key_is_well_formed():
    assert rs.RELEASE_PUBLIC_KEYS
    for k in rs.RELEASE_PUBLIC_KEYS:
        assert rs._decompress(base64.b64decode(k)) is not None


# --- Updater ---


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


@pytest.fixture
def release(monkeypatch, tmp_path, keypair):
    """A fake HF repo with node-v0.0.50 signed by the test key."""
    key, pub = keypair
    monkeypatch.setattr(
        updater,
        "verify_manifest",
        lambda m, s, *, expected_tag: rs.verify_manifest(m, s, expected_tag=expected_tag, public_keys=(pub,)),
    )
    archive = _zip_bytes({"corridorkey-node/corridorkey-node.exe": b"new build"})
    tag = "node-v0.0.50"
    manifest = _manifest(tag, {ASSET: {"sha256": hashlib.sha256(archive).hexdigest(), "size": len(archive)}})
    files = {
        f"{tag}/release.json": manifest,
        f"{tag}/release.json.sig": _sign(key, manifest, tmp_path),
        f"{tag}/{ASSET}": archive,
    }

    class Resp:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            if self.data is None:
                raise RuntimeError("404")

        def json(self):
            return self.data

    tree = [{"type": "file", "path": p, "size": len(b)} for p, b in files.items()]
    import httpx

    monkeypatch.setattr(httpx, "get", lambda url, timeout=None: Resp(tree))
    monkeypatch.setattr(updater, "_fetch_small", lambda url: _lookup(files, url))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(updater, "_gpu_variant", lambda: "nvidia")
    monkeypatch.setattr(updater, "_current_tag", lambda: "node-v0.0.49")
    monkeypatch.setattr(updater, "_staging_dir", lambda: str(tmp_path / "staging"))
    (tmp_path / "staging").mkdir()
    return files, tag, archive


def _lookup(files, url):
    path = url.split("/resolve/main/", 1)[1]
    if path not in files:
        raise RuntimeError("404")
    return files[path]


def _serve_download(monkeypatch, body: bytes):
    import contextlib

    import httpx

    class S:
        def raise_for_status(self):
            pass

        def iter_bytes(self, chunk_size=None):
            yield body

    monkeypatch.setattr(httpx, "stream", lambda *a, **k: contextlib.nullcontext(S()))


def test_signed_release_is_offered_with_manifest_hash(release):
    files, tag, archive = release
    info = updater.check_for_update()
    assert info["tag"] == tag and info["sha256"] == hashlib.sha256(archive).hexdigest() and info["size"] == len(archive)


def test_unsigned_or_mismatched_release_is_ignored(release):
    files, tag, _ = release
    del files[f"{tag}/release.json.sig"]
    assert updater.check_for_update() is None


def test_release_with_signature_from_another_key_is_ignored(release, tmp_path):
    files, tag, _ = release
    other = tmp_path / "other.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(other)], check=True, capture_output=True)
    files[f"{tag}/release.json.sig"] = _sign(other, files[f"{tag}/release.json"], tmp_path)
    assert updater.check_for_update() is None


def test_download_rejects_archive_that_does_not_match(release, monkeypatch, tmp_path):
    files, tag, archive = release
    info = updater.check_for_update()
    _serve_download(monkeypatch, archive[:-1] + b"X")
    assert updater.download_update(info) is None
    assert not list((tmp_path / "staging").iterdir())
    _serve_download(monkeypatch, archive + b"extra")
    assert updater.download_update(info) is None
    _serve_download(monkeypatch, archive)
    assert updater.download_update(info) is not None


def test_download_refuses_info_without_hash(release):
    assert updater.download_update({"name": ASSET, "size": 10, "download_url": "x"}) is None


def test_apply_refuses_archive_changed_after_download(release, monkeypatch, tmp_path):
    files, tag, archive = release
    info = updater.check_for_update()
    _serve_download(monkeypatch, archive)
    path = updater.download_update(info)
    with open(path, "ab") as f:
        f.write(b"tampered")
    launched = []
    monkeypatch.setattr(updater, "_apply_windows", lambda *a: launched.append(a))
    monkeypatch.setattr(updater, "_apply_linux", lambda *a: launched.append(a))
    updater.apply_update(path, updater._expected(info))
    assert launched == []


@pytest.mark.parametrize("name", ["../evil.exe", "/abs/evil.exe", "C:/evil.exe", "a/../../evil.exe", "..\\evil.exe"])
def test_zip_slip_is_refused(tmp_path, name):
    archive = tmp_path / "u.zip"
    archive.write_bytes(_zip_bytes({name: b"x"}))
    with pytest.raises(rs.ReleaseVerificationError, match="unsafe path"):
        updater._extract_zip(str(archive), str(tmp_path / "out"))
    assert not (tmp_path / "evil.exe").exists()


def test_tar_links_are_refused(tmp_path):
    archive = tmp_path / "u.tar.gz"
    with tarfile.open(archive, "w:gz") as t:
        info = tarfile.TarInfo("corridorkey-node/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        t.addfile(info)
    with pytest.raises(rs.ReleaseVerificationError, match="link"):
        updater._extract_tar(str(archive), str(tmp_path / "out"))


def test_apply_extracts_verified_archive(release, monkeypatch, tmp_path):
    files, tag, archive = release
    info = updater.check_for_update()
    _serve_download(monkeypatch, archive)
    path = updater.download_update(info)
    launched = []
    monkeypatch.setattr(updater, "_apply_windows", lambda src, dst: launched.append(src))
    monkeypatch.setattr(updater, "_apply_linux", lambda src, dst: launched.append(src))
    updater.apply_update(path, updater._expected(info))
    assert len(launched) == 1
    assert (
        tmp_path / "staging" / "extracted" / "corridorkey-node" / "corridorkey-node.exe"
    ).read_bytes() == b"new build"
