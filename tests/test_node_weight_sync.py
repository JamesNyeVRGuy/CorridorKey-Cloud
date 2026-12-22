"""CorridorKey 2.0-only weight sync and integrity protections."""

from __future__ import annotations

import base64
import hashlib
import os

import pytest

from web.node import weight_sync


def _touch(base, rels):
    for rel in rels:
        path = os.path.join(base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x")


def test_only_v2_sets_follow_runtime_layout():
    assert set(weight_sync.WEIGHT_SETS_V2) == {"corridorkey2", "cradio", "moge", "rvm"}
    norm = {k: v.replace(os.sep, "/") for k, v in weight_sync.WEIGHT_SETS_V2.items()}
    assert norm["corridorkey2"].endswith("weights")
    assert norm["cradio"].endswith("vfms/cradio/C-RADIOv4-SO400M")
    assert norm["moge"].endswith("vfms/moge")
    assert norm["rvm"].endswith("vfms/rvm")
    assert weight_sync.HF_REPOS["corridorkey2"]["repo"] == "nikopueringer/CorridorKey2.0"


def test_rvm_sha256_matches_official_google_storage_object():
    # SHA-256 computed from the official object; Google Storage publishes the
    # matching MD5 ZJb6kj8+tasiJbVeplXu7Q== in x-goog-hash metadata.
    assert weight_sync._PINNED_SHA256[("rvm", weight_sync._RVM_FILE)] == (
        "8821ba9f5d983b9a3746bb5fe86b9c2ea834fe9985ab7b02438b917438bf2ede"
    )


def test_weight_sets_always_v2_even_for_legacy_engine(monkeypatch):
    monkeypatch.setenv("CK_ENGINE_VERSION", "v1")
    assert weight_sync.weight_sets_for() is weight_sync.WEIGHT_SETS_V2


@pytest.mark.parametrize("name", ["corridorkey2", "cradio", "moge", "rvm"])
def test_check_weights_exist_v2(tmp_path, name):
    d = str(tmp_path / name)
    assert not weight_sync._check_weights_exist(name, d)
    _touch(d, weight_sync._REQUIRED_FILES[name])
    # Test fixtures are not trusted model payloads; pinned sets remain
    # incomplete until the downloaded files match their SHA-256 digests.
    assert not weight_sync._check_weights_exist(name, d)


def test_sync_weights_downloads_only_v2_sets_even_for_legacy_engine(monkeypatch):
    seen = []
    monkeypatch.setattr(weight_sync, "_check_weights_exist", lambda n, d: False)
    monkeypatch.setattr(weight_sync, "_download_from_hf", lambda n, d: seen.append(("hf", n)))
    monkeypatch.setattr(weight_sync, "_download_from_server", lambda u, n, d: seen.append(("srv", n)))

    weight_sync.sync_weights("http://x", engine="v1")
    assert [n for k, n in seen if k == "srv"] == ["corridorkey2", "cradio", "moge", "rvm"]
    assert not {"corridorkey", "gvm", "videomama"} & {n for _, n in seen}


def test_sync_skips_present_and_ignores_other_engine_names(monkeypatch):
    calls = []
    monkeypatch.setattr(weight_sync, "_check_weights_exist", lambda n, d: n == "moge")
    monkeypatch.setattr(weight_sync, "_download_from_hf", lambda n, d: calls.append(n))
    monkeypatch.setattr(weight_sync, "_download_from_server", lambda u, n, d: None)
    weight_sync.sync_weights("http://x", ["moge", "gvm"], engine="v2")
    assert calls == []  # moge present, gvm unknown for v2


def test_hf_falls_back_to_server(monkeypatch):
    calls = []

    def boom(name, d):
        raise RuntimeError("offline")

    monkeypatch.setattr(weight_sync, "_check_weights_exist", lambda n, d: False)
    monkeypatch.setattr(weight_sync, "_download_from_hf", boom)
    monkeypatch.setattr(weight_sync, "_download_from_server", lambda u, n, d: calls.append(n))
    weight_sync.sync_weights("http://x", ["rvm"], engine="v2")
    assert calls == ["rvm"]


def test_hf_download_urls_revision_and_exclude(monkeypatch, tmp_path):
    fetched = {}

    def fake_stream(url, local_path, label, **kw):
        fetched[label] = url
        with open(local_path, "wb") as f:
            f.write(b"x")

    monkeypatch.setattr(weight_sync, "_stream_download", fake_stream)
    monkeypatch.setattr(
        weight_sync,
        "_hf_collect_files",
        lambda repo, tree, prefix="", revision="main": ["model.safetensors", "x.pth.tar", "hf_model.py"],
    )

    class FakeClient:
        def __init__(self, *a, **k): ...
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            class R:
                def raise_for_status(self): ...
                def json(self):
                    return []

            return R()

    monkeypatch.setattr(weight_sync.httpx, "Client", FakeClient)
    weight_sync._download_from_hf("cradio", str(tmp_path / "c"))
    assert set(fetched) == {"model.safetensors"}

    fetched.clear()
    weight_sync._download_from_hf("rvm", str(tmp_path / "r"))
    assert list(fetched.values()) == [weight_sync.HF_REPOS["rvm"]["urls"][weight_sync._RVM_FILE]]


def test_hf_download_retries_transient_stream_failure_and_keeps_partial(monkeypatch, tmp_path):
    attempts = []
    destination = tmp_path / weight_sync._RVM_FILE

    def flaky_stream(url, local_path, label, **kwargs):
        attempts.append(url)
        part = local_path + ".part"
        if len(attempts) == 1:
            with open(part, "wb") as f:
                f.write(b"partial")
            raise OSError("temporary disconnect")
        assert open(part, "rb").read() == b"partial"
        with open(local_path, "wb") as f:
            f.write(b"complete")
        os.remove(part)

    monkeypatch.setattr(weight_sync, "_stream_download", flaky_stream)
    monkeypatch.setattr("time.sleep", lambda _delay: None)
    weight_sync._download_from_hf("rvm", str(tmp_path))

    assert len(attempts) == 2
    assert destination.read_bytes() == b"complete"
    assert not (tmp_path / f"{weight_sync._RVM_FILE}.part").exists()


def test_stream_download_resumes_part(monkeypatch, tmp_path):
    dest = str(tmp_path / "d" / "f.bin")
    os.makedirs(os.path.dirname(dest))
    with open(dest + ".part", "wb") as f:
        f.write(b"abc")
    seen = {}

    class Resp:
        status_code = 206
        headers = {"content-length": "3"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self): ...
        def iter_bytes(self, chunk_size=0):
            yield b"def"

    class Client:
        def __init__(self, *a, **k): ...
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def stream(self, method, url, headers=None):
            seen["headers"] = headers
            return Resp()

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    weight_sync._stream_download("http://u", dest, "f.bin")
    assert seen["headers"] == {"Range": "bytes=3-"}
    assert open(dest, "rb").read() == b"abcdef"
    assert not os.path.exists(dest + ".part")


def test_stream_download_timeout_retries_with_range_and_bounded_timeouts(monkeypatch, tmp_path):
    dest = tmp_path / "moge" / "model.pt"
    attempts = []

    class Response:
        def __init__(self, attempt):
            self.status_code = 200 if attempt == 1 else 206
            self.headers = {"content-length": "4" if attempt == 2 else "100"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self): ...

        def iter_bytes(self, chunk_size=0):
            if len(attempts) == 1:
                yield b"partial"
                raise weight_sync.httpx.ReadTimeout("connection stalled")
            yield b"tail"

    class Client:
        def __init__(self, *, timeout, **kwargs):
            assert timeout.connect == 30.0
            assert timeout.read == 60.0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method, url, headers=None):
            attempts.append(headers)
            return Response(len(attempts))

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    monkeypatch.setattr("time.sleep", lambda _delay: None)
    monkeypatch.setitem(weight_sync._PINNED_SHA256, ("moge", "model.pt"), "verified")
    monkeypatch.setattr(weight_sync, "_sha256_file", lambda _path: "verified")

    weight_sync._download_from_hf("moge", str(dest.parent))

    assert attempts == [{}, {"Range": "bytes=7-"}]
    assert dest.read_bytes() == b"partialtail"
    assert not (dest.parent / "model.pt.part").exists()


@pytest.mark.parametrize("path", ["../../evil", "/etc/passwd", "a\\\\b", "C:/foo", "./x", ""])
def test_manifest_path_rejects_unsafe_paths(tmp_path, path):
    with pytest.raises(ValueError):
        weight_sync._validated_manifest_path(path, str(tmp_path))


def test_manifest_path_rejects_symlink_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "weights"
    root.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        weight_sync._validated_manifest_path("escape/file", str(root))


def test_server_download_size_mismatch_preserves_final_and_removes_part(monkeypatch, tmp_path):
    dest = tmp_path / "weights" / "f.bin"
    dest.parent.mkdir()
    dest.write_bytes(b"old")

    class Response:
        status_code = 200

        def json(self):
            return {"files": [{"path": "f.bin", "size": 4}]}

        def raise_for_status(self): ...
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self, chunk_size=0):
            yield b"bad"

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            return Response()

        def stream(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    weight_sync._download_from_server("http://server", "moge", str(dest.parent))
    assert dest.read_bytes() == b"old"
    assert not (dest.parent / "f.bin.part").exists()


@pytest.mark.parametrize("size", [None, "3", True, -1, 3.0])
def test_server_manifest_rejects_invalid_sizes_before_download(monkeypatch, tmp_path, size):
    streams = []

    class Response:
        status_code = 200

        def json(self):
            return {"files": [{"path": "file.bin", "size": size}]}

        def raise_for_status(self): ...
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self, chunk_size=0):
            yield b"data"

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            return Response()

        def stream(self, *args, **kwargs):
            streams.append(args)
            return Response()

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    with pytest.raises(ValueError, match="Invalid manifest size"):
        weight_sync._download_from_server("http://server", "moge", str(tmp_path))
    assert not streams
    assert not (tmp_path / "file.bin").exists()


def test_server_download_url_encodes_reserved_manifest_path(monkeypatch, tmp_path):
    requested = []

    class Response:
        status_code = 200

        def json(self):
            return {"files": [{"path": "folder/a#?% space.bin", "size": 0}]}

        def raise_for_status(self): ...
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self, chunk_size=0):
            return iter(())

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            return Response()

        def stream(self, method, url):
            requested.append(url)
            return Response()

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    weight_sync._download_from_server("http://server", "moge", str(tmp_path))
    assert requested == ["http://server/api/system/weights/moge/file/folder/a%23%3F%25%20space.bin"]


@pytest.mark.parametrize("expected, succeeds", [(3, True), (4, False)])
def test_stream_download_expected_size(tmp_path, monkeypatch, expected, succeeds):
    _run_fake_stream(monkeypatch, tmp_path, b"abc", expected_size=expected, succeeds=succeeds)


@pytest.mark.parametrize(
    "digest, succeeds",
    [
        (base64.b64encode(hashlib.md5(b"abc").digest()).decode(), True),
        (base64.b64encode(hashlib.md5(b"bad").digest()).decode(), False),
    ],
)
def test_stream_download_expected_digest(tmp_path, monkeypatch, digest, succeeds):
    _run_fake_stream(monkeypatch, tmp_path, b"abc", expected_md5_b64=digest, succeeds=succeeds)


def _run_fake_stream(monkeypatch, tmp_path, content, *, expected_size=None, expected_md5_b64=None, succeeds):
    dest = str(tmp_path / "f.bin")

    class Resp:
        status_code = 200
        headers = {"content-length": str(len(content))}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self): ...
        def iter_bytes(self, chunk_size=0):
            yield content

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return Resp()

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    if succeeds:
        weight_sync._stream_download(
            "http://u", dest, "f.bin", expected_size=expected_size, expected_md5_b64=expected_md5_b64
        )
        assert open(dest, "rb").read() == content
    else:
        with pytest.raises(ValueError):
            weight_sync._stream_download(
                "http://u", dest, "f.bin", expected_size=expected_size, expected_md5_b64=expected_md5_b64
            )
        assert not os.path.exists(dest)
        assert not os.path.exists(dest + ".part")


@pytest.mark.parametrize(
    "content_range, succeeds",
    [("bytes */3", True), ("bytes */4", False), (None, False), ("garbage", False)],
)
def test_stream_download_416_requires_matching_content_range(tmp_path, monkeypatch, content_range, succeeds):
    import httpx

    dest = str(tmp_path / "file.bin")
    part = dest + ".part"
    with open(part, "wb") as f:
        f.write(b"abc")

    class Resp:
        status_code = 416
        headers = {"content-range": content_range} if content_range is not None else {}
        request = httpx.Request("GET", "http://u")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return Resp()

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    if succeeds:
        weight_sync._stream_download(
            "http://u",
            dest,
            "f.bin",
            expected_md5_b64=base64.b64encode(hashlib.md5(b"abc").digest()).decode() if succeeds else None,
        )
        assert open(dest, "rb").read() == b"abc"
        assert not os.path.exists(part)
    else:
        with pytest.raises(httpx.HTTPStatusError):
            weight_sync._stream_download("http://u", dest, "f.bin")
        assert not os.path.exists(part)
        assert not os.path.exists(dest)


def test_stream_download_416_rejects_digest_mismatch(tmp_path, monkeypatch):
    import httpx

    dest = str(tmp_path / "file.bin")
    with open(dest + ".part", "wb") as f:
        f.write(b"abc")

    class Resp:
        status_code = 416
        headers = {"content-range": "bytes */3"}
        request = httpx.Request("GET", "http://u")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return Resp()

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    with pytest.raises(ValueError, match="MD5"):
        weight_sync._stream_download("http://u", dest, "f.bin", expected_md5_b64="invalid")
    assert not os.path.exists(dest + ".part")
    assert not os.path.exists(dest)


def test_stream_download_416_rejects_incomplete_resume_and_removes_partial(tmp_path, monkeypatch):
    """A 416 is only success when the server confirms the complete part size."""
    import httpx

    dest = str(tmp_path / "incomplete.bin")
    part = dest + ".part"
    with open(part, "wb") as f:
        f.write(b"partial")

    class Resp:
        status_code = 416
        headers = {"content-range": "bytes */100"}
        request = httpx.Request("GET", "http://u")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method, url, headers):
            assert headers == {"Range": f"bytes={len(b'partial')}-"}
            return Resp()

    monkeypatch.setattr(weight_sync.httpx, "Client", Client)
    with pytest.raises(httpx.HTTPStatusError, match="partial file size could not be verified"):
        weight_sync._stream_download("http://u", dest, "f.bin", expected_size=100)

    assert not os.path.exists(part)
    assert not os.path.exists(dest)
