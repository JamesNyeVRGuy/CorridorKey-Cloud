"""The node's bundle download must identify its job, report bytes, and handle missing headers."""

import asyncio
import io
import os
import tarfile
from types import SimpleNamespace

import httpx
import pytest

from web.api.routes import nodes as nodes_routes
from web.node import file_transfer
from web.node.file_transfer import FileTransfer, TransferCancelled, TransferSizeExceeded


class _ChunkStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes], on_yield=None):
        self._chunks = chunks
        self._on_yield = on_yield

    def __iter__(self):
        for i, chunk in enumerate(self._chunks):
            if self._on_yield:
                self._on_yield(i)
            yield chunk


def _make_tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w|") as tar:
        for arcname, content in files.items():
            info = tarfile.TarInfo(arcname)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


async def _collect_streaming_body(response) -> bytes:
    parts = []
    async for chunk in response.body_iterator:
        parts.append(chunk if isinstance(chunk, bytes) else chunk.encode())
    return b"".join(parts)


@pytest.mark.parametrize(
    ("frame_range", "expected"),
    [(None, {"job_id": "job-1"}), ((2, 5), {"job_id": "job-1", "start": "2", "end": "5"})],
)
def test_bundle_download_sends_job_id(monkeypatch, tmp_path, frame_range, expected):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.params.get("job_id") != "job-1":
            return httpx.Response(404)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo("Frames/frame_000000.png")
            info.size = 3
            tar.addfile(info, io.BytesIO(b"png"))
        return httpx.Response(200, content=buf.getvalue(), headers={"X-Tar-Directory": "Frames"})

    real_client = httpx.Client
    monkeypatch.setattr(
        file_transfer.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    transfer = FileTransfer("http://server", "node-1", auth_token="token")
    transfer.set_job_id("job-1")

    count, _ = transfer.download_pass("clip", "input", str(tmp_path), frame_range=frame_range)

    assert count == 1
    assert (tmp_path / "Frames" / "frame_000000.png").read_bytes() == b"png"
    assert [(r.url.path, dict(r.url.params)) for r in requests] == [
        ("/api/nodes/node-1/files/clip/input/bundle", expected)
    ]


@pytest.mark.parametrize("opaque", [False, True])
def test_bundle_response_sets_exact_x_tar_bytes(tmp_path, opaque):
    frames_dir = tmp_path / "Frames"
    frames_dir.mkdir()
    (frames_dir / "frame_000000.exr").write_bytes(b"a" * 513)
    long_name = "frame_" + ("x" * 140) + "_000001.exr"
    (frames_dir / long_name).write_bytes(b"b" * 2048)
    (frames_dir / "nested").mkdir()
    target = tmp_path / "outside.bin"
    target.write_bytes(b"c" * 777)
    os.symlink(target, frames_dir / "frame_000002.exr")

    clip = SimpleNamespace(root_path=str(tmp_path))
    resp = nodes_routes._bundle_response(clip, "input", ["Frames"], 0, -1, opaque=opaque)
    body = asyncio.run(_collect_streaming_body(resp))

    assert "X-Tar-Bytes" in resp.headers
    assert int(resp.headers["X-Tar-Bytes"]) == len(body)
    assert len(body) % tarfile.RECORDSIZE == 0

    # Verify the streamed tar actually extracts cleanly
    with tarfile.open(fileobj=io.BytesIO(body), mode="r|") as tar:
        members = {m.name: m for m in tar}
    assert len(members) == 3


def test_bundle_response_empty_pass_sets_exact_x_tar_bytes(tmp_path):
    (tmp_path / "Frames").mkdir()
    clip = SimpleNamespace(root_path=str(tmp_path))
    resp = nodes_routes._bundle_response(clip, "input", ["Frames"], 0, -1, opaque=False)
    body = asyncio.run(_collect_streaming_body(resp))

    assert int(resp.headers["X-Tar-Bytes"]) == len(body) == tarfile.RECORDSIZE


def test_bundle_download_reports_throttled_progress_and_final(monkeypatch, tmp_path):
    raw_tar = _make_tar_bytes({"Frames/f0.bin": b"x" * (5 * 1024 * 1024)})
    chunk_size = 2 * 1024 * 1024
    chunks = [raw_tar[i : i + chunk_size] for i in range(0, len(raw_tar), chunk_size)]
    assert len(chunks) == 3

    now = [100.0]
    times = [100.0, 100.2, 100.6, 100.7]
    time_idx = [0]

    def fake_monotonic():
        return now[0]

    def on_yield(i):
        # Advance clock before each chunk is processed in iter_bytes
        if i == 0:
            now[0] = times[1]  # 0.2s after t0 -> throttled
        elif i == 1:
            now[0] = times[2]  # 0.6s after t0 -> emitted
        elif i == 2:
            now[0] = times[3]  # 0.1s after last -> throttled, final emits after loop
        time_idx[0] += 1

    monkeypatch.setattr(file_transfer._time, "monotonic", fake_monotonic)

    seen_chunk_sizes = []
    orig_iter_bytes = httpx.Response.iter_bytes

    def spy_iter_bytes(self, chunk_size=None):
        seen_chunk_sizes.append(chunk_size)
        yield from orig_iter_bytes(self, chunk_size=chunk_size)

    monkeypatch.setattr(httpx.Response, "iter_bytes", spy_iter_bytes)

    def handler(_request):
        return httpx.Response(
            200,
            stream=_ChunkStream(chunks, on_yield=on_yield),
            headers={"X-Tar-Directory": "Frames", "X-Tar-Bytes": str(len(raw_tar))},
        )

    real_client = httpx.Client
    monkeypatch.setattr(
        file_transfer.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    transfer = FileTransfer("http://server", "node-1", auth_token="token")
    transfer.set_job_id("job-1")

    events = []
    count, stats = transfer.download_pass(
        "clip", "input", str(tmp_path), on_progress=lambda cur, tot: events.append((cur, tot))
    )

    assert count == 1
    assert stats.bytes_transferred == len(raw_tar)
    assert seen_chunk_sizes == [2 * 1024 * 1024]
    assert events == [(4 * 1024 * 1024, len(raw_tar)), (len(raw_tar), len(raw_tar))]


def test_bundle_download_missing_or_invalid_header_reports_zero_total(monkeypatch, tmp_path):
    raw_tar = _make_tar_bytes({"Frames/f0.png": b"png"})
    real_client = httpx.Client

    for idx, bad_headers in enumerate(
        [
            {"X-Tar-Directory": "Frames"},
            {"X-Tar-Directory": "Frames", "X-Tar-Bytes": "not-a-number"},
            {"X-Tar-Directory": "Frames", "X-Tar-Bytes": "-5"},
        ]
    ):
        dest = tmp_path / f"case_{idx}"

        def handler(_request, headers=bad_headers):
            return httpx.Response(200, content=raw_tar, headers=headers)

        monkeypatch.setattr(
            file_transfer.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
        )
        transfer = FileTransfer("http://server", "node-1", auth_token="token")
        transfer.set_job_id("job-1")

        events = []
        count, stats = transfer.download_pass(
            "clip", "input", str(dest), on_progress=lambda cur, tot, ev=events: ev.append((cur, tot))
        )
        assert count == 1
        assert stats.bytes_transferred == len(raw_tar)
        assert events == [(len(raw_tar), 0)]


def test_bundle_download_keeps_cancel_and_max_bytes_enforcement(monkeypatch, tmp_path):
    raw_tar = _make_tar_bytes({"Frames/f0.bin": b"x" * 2048})

    def handler(_request):
        return httpx.Response(
            200,
            content=raw_tar,
            headers={"X-Tar-Directory": "Frames", "X-Tar-Bytes": str(len(raw_tar))},
        )

    real_client = httpx.Client
    monkeypatch.setattr(
        file_transfer.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    transfer = FileTransfer("http://server", "node-1", auth_token="token")
    transfer.set_job_id("job-1")

    with pytest.raises(TransferCancelled):
        transfer.download_pass("clip", "input", str(tmp_path / "cancel"), is_cancelled=lambda: True)

    with pytest.raises(TransferSizeExceeded):
        transfer.download_pass("clip", "input", str(tmp_path / "limit"), max_bytes=1024)


def test_per_file_fallback_reports_throttled_progress_with_zero_total(monkeypatch, tmp_path):
    now = [10.0]
    monkeypatch.setattr(file_transfer._time, "monotonic", lambda: now[0])

    def handler(request):
        if request.url.path.endswith("/bundle"):
            return httpx.Response(404)
        if request.url.path.endswith("/input"):
            return httpx.Response(200, json={"directory": "Frames", "files": ["f0.bin", "f1.bin", "f2.bin"]})
        if request.url.path.endswith("/f0.bin"):
            now[0] = 10.2  # throttled
            return httpx.Response(200, content=b"a" * 100)
        if request.url.path.endswith("/f1.bin"):
            now[0] = 10.6  # emitted
            return httpx.Response(200, content=b"b" * 200)
        now[0] = 10.7  # throttled, final emits after loop
        return httpx.Response(200, content=b"c" * 300)

    real_client = httpx.Client
    monkeypatch.setattr(
        file_transfer.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    transfer = FileTransfer("http://server", "node-1", auth_token="token")
    transfer.set_job_id("job-1")

    events = []
    count, stats = transfer.download_pass(
        "clip", "input", str(tmp_path), on_progress=lambda cur, tot: events.append((cur, tot))
    )

    assert count == 3
    assert stats.bytes_transferred == 600
    assert events == [(300, 0), (600, 0)]
