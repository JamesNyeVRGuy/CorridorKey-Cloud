"""Passwords and tokens of a failed request must not reach Sentry."""

import json
import uuid

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from web.api import sentry_setup

sentry_sdk = pytest.importorskip("sentry_sdk")


@pytest.fixture
def events(monkeypatch):
    """The repo's init_sentry(), sending everything to a list."""
    sent = []

    class Capture(sentry_sdk.Transport):
        def capture_envelope(self, envelope):
            sent.extend(item.payload.json for item in envelope.items if item.payload.json)

    real_init = sentry_sdk.init
    monkeypatch.setattr(
        sentry_sdk, "init", lambda **kw: real_init(**{**kw, "transport": Capture, "traces_sample_rate": 1.0})
    )
    monkeypatch.setattr(sentry_setup, "SENTRY_DSN", "https://key@sentry.invalid/1")
    sentry_setup.init_sentry()
    assert sentry_sdk.get_client().is_active()
    yield sent
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


def test_failed_request_reports_no_secrets(events):
    secret = uuid.uuid4().hex  # random: events quote the source lines around an error
    app = FastAPI()

    @app.post("/change")
    async def change(request: Request):
        kept_in_a_local = (await request.json())["current_password"]
        raise RuntimeError(f"failed after {len(kept_in_a_local)} characters")

    client = TestClient(app, raise_server_exceptions=False)
    body = {"token_hash": secret, "current_password": secret, "new_password": secret}
    headers = {
        "Authorization": f"Bearer {secret}",
        "X-Refresh-Token": secret,
        "x-ck-node-token": secret,
        "Cookie": f"ck_media={secret}",
    }
    assert client.post("/change", json=body, headers=headers).status_code == 500

    sentry_sdk.flush()
    assert any("exception" in e for e in events)
    assert any(e.get("type") == "transaction" for e in events)
    assert secret not in json.dumps(events)
