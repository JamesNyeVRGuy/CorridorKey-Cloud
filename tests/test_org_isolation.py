"""Tests for per-org file isolation (CRKY-10)."""

import json
import os
from unittest.mock import MagicMock

import pytest

from backend import clip_state
from backend.errors import CorridorKeyError
from backend.job_queue import GPUJob, JobType
from backend.service import CorridorKeyService
from tests._org_helpers import create_user_with_org
from web.api import auth, gpu_sandbox, worker
from web.api.auth import UserContext
from web.api.org_isolation import resolve_clips_dir, set_base_clips_dir, validate_clip_access


@pytest.fixture
def setup_isolation(migrated_postgres, tmp_path, monkeypatch):
    """Initialize Postgres-backed org store and base clips dir for isolation tests."""
    import web.api.orgs as orgs_mod

    set_base_clips_dir(str(tmp_path))
    monkeypatch.setattr(orgs_mod, "_org_store", None)

    yield tmp_path

    orgs_mod._org_store = None


def _make_request(user: UserContext | None = None) -> MagicMock:
    request = MagicMock()
    request.state.user = user
    request.headers = {}  # Real dict so .get() works correctly
    request.query_params = {}  # Real dict for ?org= fallback
    return request


class TestResolveClipsDir:
    def test_auth_disabled_returns_base(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", False)
        request = _make_request()
        result = resolve_clips_dir(request)
        assert result == str(setup_isolation)

    def test_no_user_returns_base(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
        request = _make_request(user=None)
        result = resolve_clips_dir(request)
        assert result == str(setup_isolation)

    def test_user_gets_org_scoped_dir(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)

        from web.api.orgs import get_org_store

        user, org = create_user_with_org(get_org_store(), "user-1", "a@b.com", org_name="Studio")
        request = _make_request(user=user)
        result = resolve_clips_dir(request)
        assert result == os.path.join(str(setup_isolation), org.org_id)
        assert os.path.isdir(result)

    def test_user_with_no_orgs_gets_personal(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)

        user = UserContext(user_id="new-user", email="new@test.com", tier="member")
        request = _make_request(user=user)
        result = resolve_clips_dir(request)
        # Should have created a personal org and returned its dir
        assert str(setup_isolation) in result
        assert result != str(setup_isolation)

    def test_explicit_org_id_not_member_falls_back_to_personal(self, setup_isolation, monkeypatch):
        """CRKY-196: when the client sends an X-Org-Id the user isn't a member
        of (usually a stale cached value after a membership change), fall
        back to the user's personal org instead of raising 403. The user
        still only sees their own data, and uploads / clip browsing succeed
        instead of looking broken."""
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)

        from web.api.orgs import get_org_store

        store = get_org_store()
        org = store.create_org("Other Studio", "user-2")

        # user-1 is NOT a member of the other org
        user = UserContext(user_id="user-1", email="a@b.com", tier="member")
        request = _make_request(user=user)
        result = resolve_clips_dir(request, org_id=org.org_id)
        # Resolves to user-1's personal org, not the org they tried to access
        assert str(setup_isolation) in result
        assert org.org_id not in result

    def test_admin_can_access_any_org(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)

        from web.api.orgs import get_org_store

        store = get_org_store()
        org = store.create_org("Other Studio", "user-2")

        user = UserContext(user_id="admin-1", email="admin@b.com", tier="platform_admin")
        request = _make_request(user=user)
        result = resolve_clips_dir(request, org_id=org.org_id)
        assert org.org_id in result


class TestValidateClipAccess:
    def test_auth_disabled_allows_all(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", False)
        request = _make_request()
        assert validate_clip_access(request, "/any/path")

    def test_no_user_allows(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
        request = _make_request(user=None)
        assert validate_clip_access(request, "/any/path")

    def test_admin_allows_all(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
        user = UserContext(user_id="admin", email="a@b.com", tier="platform_admin")
        request = _make_request(user=user)
        assert validate_clip_access(request, "/any/path")

    def test_user_can_access_own_org(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)

        from web.api.orgs import get_org_store

        user, org = create_user_with_org(get_org_store(), "user-1", "a@b.com", org_name="My Studio")

        clip_path = os.path.join(str(setup_isolation), org.org_id, "clips", "my_clip")
        os.makedirs(clip_path, exist_ok=True)

        request = _make_request(user=user)
        assert validate_clip_access(request, clip_path)

    def test_user_cannot_access_other_org(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)

        from web.api.orgs import get_org_store

        store = get_org_store()
        org = store.create_org("Other Studio", "user-2")

        clip_path = os.path.join(str(setup_isolation), org.org_id, "clips", "secret_clip")

        user = UserContext(user_id="user-1", email="a@b.com", tier="member")
        request = _make_request(user=user)
        with pytest.raises(Exception) as exc_info:
            validate_clip_access(request, clip_path)
        assert exc_info.value.status_code == 403


class TestJobOrgMatchesClipsDir:
    """CKC-87: a job's org must be the org whose clips folder held its clip."""

    def _two_org_user(self, monkeypatch):
        from web.api.orgs import get_org_store

        store = get_org_store()
        team = store.create_org("Team", "user-2")
        personal = store.ensure_personal_org("user-2", "two@test.com")
        # Pin the team org first, so list_user_orgs()[0] is not the personal org
        # (the old job stamp took [0], which is how the bug showed up).
        real_list = store.list_user_orgs
        monkeypatch.setattr(
            store,
            "list_user_orgs",
            lambda uid: sorted(real_list(uid), key=lambda o: o.org_id != team.org_id),
        )
        assert store.list_user_orgs("user-2")[0].org_id == team.org_id
        user = UserContext(user_id="user-2", email="two@test.com", tier="member")
        return user, team, personal

    def _stamp(self, request, monkeypatch):
        import web.api.routes.jobs as jobs_mod
        import web.api.tier_limits as tier_limits_mod
        from backend.job_queue import GPUJob, JobType

        monkeypatch.setattr(jobs_mod, "check_credit_balance", lambda *a, **k: None)
        monkeypatch.setattr(tier_limits_mod, "check_tier_limits", lambda *a, **k: None)
        return jobs_mod._stamp_job(GPUJob(job_type=JobType.INFERENCE, clip_name="clip"), request)

    def test_no_header_stamps_personal_org(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
        user, _team, personal = self._two_org_user(monkeypatch)
        request = _make_request(user=user)

        clips_dir = resolve_clips_dir(request)
        job = self._stamp(request, monkeypatch)

        assert clips_dir == os.path.join(str(setup_isolation), personal.org_id)
        assert job.org_id == personal.org_id

    def test_stale_header_stamps_same_org_as_clips_dir(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
        user, _team, personal = self._two_org_user(monkeypatch)
        request = _make_request(user=user)
        request.headers = {"X-Org-Id": "not-a-member-org"}

        assert os.path.basename(resolve_clips_dir(request)) == personal.org_id
        assert self._stamp(request, monkeypatch).org_id == personal.org_id

    def test_query_param_org_used_for_both(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
        user, team, _personal = self._two_org_user(monkeypatch)
        request = _make_request(user=user)
        request.query_params = {"org": team.org_id}

        assert os.path.basename(resolve_clips_dir(request)) == team.org_id
        assert self._stamp(request, monkeypatch).org_id == team.org_id

    def test_header_org_used_for_both(self, setup_isolation, monkeypatch):
        import web.api.org_isolation as mod

        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
        user, team, _personal = self._two_org_user(monkeypatch)
        request = _make_request(user=user)
        request.headers = {"X-Org-Id": team.org_id}

        assert os.path.basename(resolve_clips_dir(request)) == team.org_id
        assert self._stamp(request, monkeypatch).org_id == team.org_id

    def test_resolve_org_id_does_not_create_personal_org(self, setup_isolation, monkeypatch):
        from web.api.org_isolation import resolve_org_id
        from web.api.orgs import get_org_store

        user = UserContext(user_id="lonely", email="l@test.com", tier="member")
        assert resolve_org_id(_make_request(user=user)) is None
        assert get_org_store().list_user_orgs("lonely") == []


class TestExternalOriginalPath:
    """A clip with an empty Source/ falls back to the path in its metadata."""

    @staticmethod
    def _clip(base, original):
        root = base / "org-a" / "project" / "clips" / "shot"
        (root / "Source").mkdir(parents=True)
        (root / "clip.json").write_text(json.dumps({"source": {"original_path": str(original)}}))
        return root

    @staticmethod
    def _scan(base, monkeypatch, *, auth_enabled):
        monkeypatch.setattr(auth, "AUTH_ENABLED", auth_enabled)
        # Stands in for a decoder: the refused file must never be handed to one.
        opened = []
        monkeypatch.setattr(clip_state, "_video_frame_counter", lambda path: opened.append(path) or 5)
        clips = clip_state.scan_clips_dir(str(base / "org-a"), allow_standalone_videos=False)
        return clips, opened

    @pytest.mark.parametrize("target", ["outside", "other_org", "link", "missing"])
    def test_outside_the_organization_is_refused(self, setup_isolation, monkeypatch, target):
        base = setup_isolation
        outside = base.parent / f"{base.name}-outside.mp4"
        outside.write_bytes(b"x")
        other_org = base / "org-b" / "theirs.mp4"
        other_org.parent.mkdir()
        other_org.write_bytes(b"x")
        (base / "org-a").mkdir()
        link = base / "org-a" / "link.mp4"
        link.symlink_to(outside)
        original = {"outside": outside, "other_org": other_org, "link": link, "missing": base / "no.mp4"}[target]
        self._clip(base, original)

        (clip,), opened = self._scan(base, monkeypatch, auth_enabled=True)

        assert clip.input_asset is None and not opened
        assert clip.state == clip_state.ClipState.ERROR
        assert clip.error_message == "The source video is outside your organization's folder. Upload it again."

    def test_inside_the_organization_is_used(self, setup_isolation, monkeypatch):
        video = setup_isolation / "org-a" / "shared.mp4"
        video.parent.mkdir()
        video.write_bytes(b"x")
        self._clip(setup_isolation, video)
        (clip,), _ = self._scan(setup_isolation, monkeypatch, auth_enabled=True)
        assert clip.input_asset.path == str(video) and clip.error_message is None

    def test_sign_in_off_changes_nothing(self, setup_isolation, monkeypatch):
        outside = setup_isolation.parent / f"{setup_isolation.name}-local.mp4"
        outside.write_bytes(b"x")
        self._clip(setup_isolation, outside)
        (clip,), _ = self._scan(setup_isolation, monkeypatch, auth_enabled=False)
        assert clip.input_asset.path == str(outside) and clip.error_message is None

    def test_a_job_on_a_refused_clip_fails_with_the_reason(self, setup_isolation, monkeypatch):
        self._clip(setup_isolation, setup_isolation / "org-b" / "theirs.mp4")
        monkeypatch.setattr(auth, "AUTH_ENABLED", True)
        monkeypatch.setattr(gpu_sandbox, "get_pool", lambda: pytest.fail("reached a worker"))
        job = GPUJob(job_type=JobType.INFERENCE, clip_name="shot")
        with pytest.raises(CorridorKeyError, match="outside your organization"):
            worker._execute_gpu_job(CorridorKeyService(), job, str(setup_isolation / "org-a"))
