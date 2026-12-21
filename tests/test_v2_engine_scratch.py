from backend.v2_engine import make_scratch_dir


def test_scratch_dirs_are_isolated_by_job_and_range(tmp_path, monkeypatch):
    monkeypatch.setenv("CK_TEMP_DIR", str(tmp_path))

    first = make_scratch_dir("same-clip", (0, 10))
    second = make_scratch_dir("same-clip", (10, 20))
    other_job = make_scratch_dir("another-job", (0, 10))

    assert first != second
    assert first != other_job
    assert first.parent == tmp_path / "corridorkey_v2"


def test_scratch_dir_does_not_delete_existing_job_data(tmp_path, monkeypatch):
    monkeypatch.setenv("CK_TEMP_DIR", str(tmp_path))
    first = make_scratch_dir("job-123")
    marker = first / "in-progress.exr"
    marker.write_bytes(b"preserve")

    try:
        make_scratch_dir("job-123")
    except FileExistsError:
        pass
    else:
        raise AssertionError("duplicate job scratch directory should be rejected")

    assert marker.read_bytes() == b"preserve"
