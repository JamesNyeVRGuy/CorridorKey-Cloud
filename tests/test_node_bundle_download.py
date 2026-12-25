"""The node's bundle download must identify its job, or the server answers 404."""

import io
import tarfile

import httpx
import pytest

from web.node import file_transfer
from web.node.file_transfer import FileTransfer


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
