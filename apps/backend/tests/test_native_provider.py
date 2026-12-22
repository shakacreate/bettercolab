"""Offline checks for the versioned Google provider. No external requests or CU."""
import asyncio
import base64
import hashlib
import httpx
import json
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from bettercolab_backend import adc
from bettercolab_backend.auth import AuthManager, ProviderError
from bettercolab_backend.provider import ColabProvider, _origin


class MemoryCredentials:
    def __init__(self):
        self.data = None

    def get(self):
        return self.data

    def set(self, value):
        self.data = value

    def clear(self):
        self.data = None


class AuthStub:
    drive_mounted = False
    ready = True

    async def access_token(self):
        return "offline-token"

    async def close(self):
        pass


def test_native_colab_provider_allocates_and_releases_only_named_runtime(tmp_path):
    seen = []
    runtime_proxy = {"url": "https://8080-gpu-offline.us-west1-0.prod.colab.dev/",
                     "token": "test-runtime-token", "tokenExpiresInSeconds": 3600}

    def mock(request):
        assert str(request.url.host) == "colab.research.google.com"
        assert request.headers["authorization"] == "Bearer offline-token"
        assert request.headers["x-colab-client-agent"] == "colab-cli"
        assert request.url.params["authuser"] == "0"
        path = request.url.path
        seen.append((request.method, path))
        if path == "/tun/m/ccu-info":
            return httpx.Response(200, text=")]}'\n" + json.dumps({"currentBalance": 10, "consumptionRateHourly": 2}))
        if path == "/tun/m/assign":
            assert len(request.url.params["nbh"]) == 44 and request.url.params["nbh"].endswith("." * 8)
            assert request.url.params["variant"] == "GPU"
            assert request.url.params["accelerator"] == "A100"
            assert request.url.params["shape"] == "hm"
            if request.method == "GET":
                return httpx.Response(200, json={"token": "test-allocate-csrf"})
            assert request.headers["x-goog-colab-token"] == "test-allocate-csrf"
            return httpx.Response(200, json={"accelerator": "A100", "endpoint": "test-session",
                                             "runtimeProxyInfo": runtime_proxy})
        assert path == "/tun/m/unassign/test-session"
        if request.method == "GET":
            return httpx.Response(200, json={"token": "test-release-csrf"})
        assert request.headers["x-goog-colab-token"] == "test-release-csrf"
        return httpx.Response(200, json={})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as http:
            provider = ColabProvider(AuthStub(), tmp_path, client=http)
            assert await provider._cu() == (10.0, 2.0)
            allocated = await provider._allocate("A100_80G", True)
            assert allocated.endpoint == "test-session"
            assert "test-runtime-token" not in repr(allocated)
            assert allocated.token_expires_at > time.time()
            await provider._release(allocated)

    asyncio.run(scenario())
    assert seen == [
        ("GET", "/tun/m/ccu-info"), ("GET", "/tun/m/assign"), ("POST", "/tun/m/assign"),
        ("GET", "/tun/m/unassign/test-session"), ("POST", "/tun/m/unassign/test-session"),
    ]


def test_native_provider_refuses_untrusted_or_non_tls_runtime_domains():
    for origin in (
        "http://8080-gpu-offline.us-west1-0.prod.colab.dev/",
        "https://prod.colab.dev.attacker.invalid/",
        "https://up:password@8080-gpu-offline.us-west1-0.prod.colab.dev/",
        "https://8080-gpu-offline.us-west1-0.prod.colab.dev:444/",
        "https://127.0.0.1:8765/",
    ):
        with pytest.raises(ProviderError):
            _origin(origin)


def test_oauth_pkce_account_and_keyring_without_google(tmp_path, monkeypatch):
    monkeypatch.delenv("BETTERCOLAB_GOOGLE_OAUTH_CONFIG", raising=False)
    cfg = {"installed": {"client_id": "mock.apps.googleusercontent.com", "client_secret": "stub"}}
    (tmp_path / "google-oauth-client.json").write_text(json.dumps(cfg))
    store = MemoryCredentials()
    seen = {}

    def started(uri):
        parsed = urlsplit(uri)
        assert parsed.scheme == "https" and parsed.hostname == "accounts.google.com"
        spec = parse_qs(parsed.query)
        seen.update(spec)
        callback = urlsplit(spec["redirect_uri"][0])
        assert callback.hostname == "127.0.0.1"
        assert spec["code_challenge_method"] == ["S256"]
        async def finish():
            r, w = await asyncio.open_connection(callback.hostname, callback.port)
            w.write(f"GET {callback.path}?state={spec['state'][0]}&code=only-local HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            await w.drain()
            assert (await r.read()).startswith(b"HTTP/1.1 200")
            w.close()
            await w.wait_closed()
        asyncio.run_coroutine_threadsafe(finish(), loop)
        return True

    def mock(request):
        if request.url.host == "oauth2.googleapis.com":
            data = parse_qs(request.content.decode("ascii"))
            assert data["code"] == ["only-local"]
            got_challenge = base64.urlsafe_b64encode(hashlib.sha256(
                data["code_verifier"][0].encode()
            ).digest()).decode().rstrip("=")
            assert [got_challenge] == seen["code_challenge"]
            return httpx.Response(200, json={"access_token": "short-life", "refresh_token": "stub-refresh", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer short-life"
        if request.url.path == "/tun/m/assignments":
            return httpx.Response(200,json={"assignments":[]})
        return httpx.Response(200, json={"sub": "mock-id", "email": "abc@example.com", "email_verified": True})

    async def scenario():
        nonlocal loop
        loop = asyncio.get_running_loop()
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as http:
            auth = AuthManager(tmp_path, store=store, browser=started, client=http)
            assert not (await auth.status())["authenticated"]
            result = await auth.login("custom")
            assert result == {"authenticated":True, "driveMounted":False, "email":"a***@example.com",
                              "authMethod":"custom", "adcAvailable":bool(adc.executable()),
                              "customClientConfigured":True}
            assert await auth.access_token() == "short-life"
            assert json.loads(store.data)["refresh_token"] == "stub-refresh"
            assert not list(Path(tmp_path).glob("*token*"))
            await auth.logout()
            assert not (await auth.status())["authenticated"]
            assert store.data is None
    loop = None
    asyncio.run(scenario())


def test_assign_retries_on_503_with_same_nbh_and_refreshed_xsrf(tmp_path, monkeypatch):
    monkeypatch.setenv("BETTERCOLAB_ASSIGN_BACKOFF", "0")
    monkeypatch.setenv("BETTERCOLAB_ASSIGN_RETRIES", "2")
    calls = []
    post_count = 0
    runtime_proxy = {"url": "https://8080-gpu-offline.us-west1-0.prod.colab.dev/",
                     "token": "retry-runtime-token", "tokenExpiresInSeconds": 3600}

    def mock(request):
        nonlocal post_count
        calls.append((request.method, request.url.path, request.url.params.get("nbh")))
        if request.url.path == "/tun/m/assign":
            assert "shape" not in request.url.params
            if request.method == "GET":
                return httpx.Response(200, json={"token": f"xsrf-{post_count}"})
            post_count += 1
            assert request.headers["x-goog-colab-token"] == f"xsrf-{post_count - 1}"
            if post_count == 1:
                return httpx.Response(503, json={"outcome": "CAPACITY"})
            return httpx.Response(200, json={"accelerator": "A100", "endpoint": "retry-ep",
                                             "runtimeProxyInfo": runtime_proxy})
        return httpx.Response(404)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as http:
            provider = ColabProvider(AuthStub(), tmp_path, client=http)
            rt = await provider._allocate("A100_40G", False)
            assert rt.endpoint == "retry-ep"

    asyncio.run(scenario())
    assert [c[:2] for c in calls] == [
        ("GET", "/tun/m/assign"),
        ("POST", "/tun/m/assign"),
        ("GET", "/tun/m/assign"),
        ("POST", "/tun/m/assign"),
    ]
    assert len({c[2] for c in calls}) == 1


def test_runtime_status_reads_account_cu_before_gpu_connect(tmp_path):
    from bettercolab_backend.colab_runtime import RuntimeManager
    from bettercolab_backend.config import ConfigStore
    from bettercolab_backend.ws_hub import EventHub

    class AuthedStub(AuthStub):
        async def status(self):
            return {"authenticated": True, "driveMounted": False}

    def mock(request):
        assert request.url.path == "/tun/m/ccu-info"
        return httpx.Response(200, text=")]}'\n" + json.dumps({"currentBalance": 92.5, "consumptionRateHourly": 5.2}))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as http:
            provider = ColabProvider(AuthedStub(), tmp_path, client=http)
            rm = RuntimeManager(provider, ConfigStore(tmp_path), EventHub())
            async with rm.hub.subscribe() as events:
                st = await rm.status()
                assert st["state"] == "disconnected"
                # First request returns the cache; real balance arrives without
                # polling via the existing WS contract, not by blocking REST.
                tick = await asyncio.wait_for(events.get(), 1)
                assert tick["type"] == "telemetry.tick"
                assert tick["payload"]["cuRemaining"] == 92.5
                assert (await rm.status())["cuRemaining"] == 92.5
            await rm.stop()

    asyncio.run(scenario())


def test_probe_forward_retries_transient_error_in_place_but_not_security_error(tmp_path, monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as http:
            provider = ColabProvider(AuthStub(), tmp_path, client=http)
            provider._kernel_ids["mount"] = "stale-mount-kernel"
            calls = []

            async def flaky_once():
                calls.append("once")
                if len(calls) == 1:
                    raise ProviderError("OpenSSH 严格主机校验或回环转发未完成（退出码 255）。[ws=timeout]")

            monkeypatch.setattr(provider, "_probe_forward_once", flaky_once)
            await provider._probe_forward()
            assert calls == ["once", "once"]
            assert "mount" not in provider._kernel_ids

            sec_calls = []

            async def security_once():
                sec_calls.append("sec")
                raise ProviderError("实例与已固定的主机密钥不一致，已停止连接。")

            monkeypatch.setattr(provider, "_probe_forward_once", security_once)
            with pytest.raises(ProviderError, match="主机密钥不一致"):
                await provider._probe_forward()
            assert sec_calls == ["sec"]

    asyncio.run(scenario())
