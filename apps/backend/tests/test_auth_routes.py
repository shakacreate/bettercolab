"""The Windows sidecar's real FastAPI routes. Only OS keyring/gcloud/Google I/O are fixtures."""
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from bettercolab_backend import adc
from bettercolab_backend.auth import ProviderError
from bettercolab_backend.main import create_app
from test_native_provider import MemoryCredentials


@pytest.mark.parametrize("method", ["adc", "custom"])
def test_restored_keyring_only_binds_on_login_and_logout_forgets_balance(tmp_path, monkeypatch, method):
    monkeypatch.delenv("BETTERCOLAB_GOOGLE_OAUTH_CONFIG", raising=False)
    monkeypatch.setattr(adc, "executable", lambda: "fixture-gcloud")
    store = MemoryCredentials()
    private_email = "private.account@example.org"
    if method == "adc":
        record = {"type": "authorized_user", "client_id": "unused", "client_secret": "unused",
                  "refresh_token": "fixture-refresh-secret"}
        store.set(json.dumps({"method": method, "email": private_email, "adc": record}))
    else:
        cid = "demo.apps.googleusercontent.com"
        (tmp_path / "google-oauth-client.json").write_text(json.dumps({"installed": {"client_id": cid}}))
        store.set(json.dumps({"method": method, "email": private_email, "client_id": cid,
                              "subject": "fixture-account", "refresh_token": "fixture-refresh-secret",
                              "access_token": "old-access", "expires_at": time.time() + 3000, "bound": True}))

    calls = []
    async def refresh(record, proxy):
        assert record["refresh_token"] == "fixture-refresh-secret"
        calls.append("refresh")
        return "fixture-access-secret"
    async def no_consent(*args):
        pytest.fail("restoring the saved account must not trigger browser consent")
    monkeypatch.setattr(adc, "refresh", refresh)
    monkeypatch.setattr(adc, "authorize", no_consent)

    def google(req):
        path = req.url.path
        calls.append(path)
        if path == "/token":
            assert req.method == "POST" and "grant_type=refresh_token" in req.content.decode()
            return httpx.Response(200, json={"access_token": "fixture-access-secret", "expires_in": 3600})
        assert req.method == "GET" and req.headers["Authorization"] == "Bearer fixture-access-secret"
        if path == "/v1/userinfo":
            return httpx.Response(200, json={"sub": "fixture-account", "email": private_email, "email_verified": True})
        if path == "/tun/m/assignments":
            return httpx.Response(200, json={"assignments": []})
        assert path == "/tun/m/ccu-info"  # No alloc or other remote mutation.
        return httpx.Response(200, json={"currentBalance": 198.6875, "consumptionRateHourly": 0})

    app = create_app(state_dir=tmp_path)
    auth, provider = app.state.auth, app.state.runtime.provider
    auth._store = store
    auth._open_browser = lambda *_: pytest.fail("restore opened an interactive browser")
    auth._http = provider._http = httpx.AsyncClient(transport=httpx.MockTransport(google))
    provider._last_cu, provider._last_cu_at = (721, 5), time.monotonic()
    with TestClient(app, base_url="http://127.0.0.1:8765") as http:
        before = http.get("/api/v1/auth/status").json()
        assert not before["authenticated"] and before["email"] == "p***@example.org"
        with pytest.raises(ProviderError, match="确认绑定"):
            http.portal.call(auth.access_token)
        assert not calls
        bound = http.post("/api/v1/auth/login", json={"method": "auto"})
        assert bound.status_code == 200 and bound.json()["authenticated"]
        assert bound.json()["authMethod"] == method
        assert calls[:3] == ["refresh" if method == "adc" else "/token", "/v1/userinfo", "/tun/m/assignments"]
        for _ in range(60):
            snapshot = http.get("/api/v1/colab/status").json()
            assert snapshot["cuRemaining"] != 721
            if snapshot["cuRemaining"] == 198.6875:
                break
            time.sleep(0.01)
        assert snapshot["cuRemaining"] == 198.6875
        ended = http.post("/api/v1/auth/logout")
        assert ended.status_code == 200 and not ended.content
        assert store.get() is None and provider._last_cu is None
        assert http.get("/api/v1/colab/status").json()["cuRemaining"] == 0
        assert not http.get("/api/v1/auth/status").json()["authenticated"]
        evidence = json.dumps([bound.json(), before, http.get("/api/v1/logs").json()])
        assert all(secret not in evidence for secret in [private_email, "fixture-refresh-secret", "fixture-access-secret"])


def test_failed_custom_restore_does_not_publish_bound_account_or_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("BETTERCOLAB_GOOGLE_OAUTH_CONFIG", raising=False)
    cid = "demo.apps.googleusercontent.com"
    (tmp_path / "google-oauth-client.json").write_text(json.dumps({"installed": {"client_id": cid}}))
    store = MemoryCredentials()
    store.set(json.dumps({"method": "custom", "subject": "saved-sub", "client_id": cid,
                          "email": "original@example.org", "refresh_token": "fixture-refresh-secret",
                          "access_token": "old-access", "expires_at": 1}))
    def mismatched(req):
        if req.url.path == "/token":
            return httpx.Response(200, json={"access_token": "fixture-secret", "expires_in": 3600})
        assert req.url.path == "/v1/userinfo"
        return httpx.Response(200, json={"sub": "different-sub", "email": "other.private@example.org",
                                        "email_verified": True})
    app = create_app(state_dir=tmp_path)
    app.state.auth._store = store
    app.state.auth._http = app.state.runtime.provider._http = httpx.AsyncClient(
        transport=httpx.MockTransport(mismatched))
    with TestClient(app, base_url="http://localhost") as http:
        response = http.post("/api/v1/auth/login")
        assert response.status_code == 503 and "退出后重新绑定" in response.json()["detail"]
        assert http.get("/api/v1/auth/status").json()["authenticated"] is False
        assert json.loads(store.get())["subject"] == "saved-sub"
        surface = response.text + http.get("/api/v1/logs").text
        assert all(value not in surface for value in ("fixture-secret", "other.private@example.org", "fixture-refresh-secret"))
