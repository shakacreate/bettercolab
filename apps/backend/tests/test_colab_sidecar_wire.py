"""Exercise the shipped FastAPI/WS entry points with no Google traffic."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from bettercolab_backend.main import create_app
from bettercolab_backend.provider import ColabProvider
from bettercolab_backend.ws_hub import sanitize_log


@pytest.mark.parametrize("failure", ["assignment", "drive"])
def test_live_routes_fan_out_sanitized_upstream_failure(tmp_path, monkeypatch, failure):
    # Real sidecar, runtime manager, provider, and WebSocket hub. Only the
    # Google HTTP transport and entry-level identity/OpenSSH checks are faked.
    app = create_app(state_dir=tmp_path)
    auth = app.state.auth
    runtime = app.state.runtime
    transport = runtime.provider
    assert isinstance(transport, ColabProvider)
    secrets = ("no-echo-bearer", "no-echo-xsrf", "no-echo-proxy", "private.person@example.test", "no-echo-query")
    methods, releases, opened = [], [], []
    uri = "https://accounts.google.com/consent?token=" + secrets[4]

    async def gpu():
        return {"gpuName": "L4", "vramTotalGb": 24}

    async def mount(confirmation=None):
        await transport._drive_authorize(transport._current())

    monkeypatch.setattr(transport, "_wait_first_stats", gpu)
    monkeypatch.setattr(transport, "_mount", mount)
    monkeypatch.setattr(auth, "_open_browser", lambda url: opened.append(url) or True)
    monkeypatch.setattr("bettercolab_backend.drive_auth._RETRY_DELAYS", (0,))

    async def status():
        return {"authenticated": True, "driveMounted": False, "authMethod": "adc"}

    async def token():
        return secrets[0]

    def reply(request):
        assert request.url.host == "colab.research.google.com"
        path = request.url.path
        if path.endswith("ccu-info"):
            return httpx.Response(200, json={"currentBalance": 73.625, "consumptionRateHourly": 0,
                                             "assignmentsCount": 0, "eligibleGpus": ["L4"]})
        if path.endswith("assignments"):
            return httpx.Response(200, json={"assignments": []})
        if path.endswith("/unassign/our-ep"):
            releases.append(request.method)
            return httpx.Response(200, json={"token": secrets[1]} if request.method == "GET" else {})
        if path.endswith("/credentials-propagation/our-ep"):
            if request.method == "GET":
                return httpx.Response(200, json={"token": secrets[1]})
            if request.url.params["dryrun"] == "true":
                return httpx.Response(200, json={"unauthorized_redirect_uri": uri})
            return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED",
                                                        "message": " ".join(secrets) + uri}})
        assert path.endswith("/assign")
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"token": secrets[1]})
        assert request.headers["X-Goog-Colab-Token"] == secrets[1]
        if failure == "drive":
            return httpx.Response(200, json={"endpoint": "our-ep", "runtimeProxyInfo": {
                "url": "https://example.prod.colab.dev", "token": secrets[2]}})
        data = {"outcome": "QUOTA_DENIED_REQUESTED_VARIANTS", "reason": "RESOURCE_EXHAUSTED",
                "message": " ".join(secrets[:4]) + " https://example.test/ref?access=" + secrets[4]}
        return httpx.Response(503, text=")]}'\n" + json.dumps(data))

    monkeypatch.setattr(auth, "status", status)
    monkeypatch.setattr(auth, "access_token", token)
    monkeypatch.setattr("bettercolab_backend.provider.shutil.which", lambda name: name)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        real_http = transport._http
        transport._http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        try:
            with client.websocket_connect("ws://127.0.0.1:8765/ws/events") as socket:
                response = client.post("/api/v1/colab/connect", json={"gpuTier": "L4", "highMem": False})
                assert response.status_code == 503, response.text
                state = client.get("/api/v1/colab/status").json()
                assert state["state"] == "error"
                assert state["cuRemaining"] == 73.625
                logs = client.get("/api/v1/logs")
                assert logs.status_code == 200
                # A marker bounds the number of reads without fragile sleeps.
                client.portal.call(app.state.hub.log, "INFO", "test", "wire-test-finished")
                events = []
                for _ in range(40):
                    event = socket.receive_json()
                    events.append(event)
                    if event["payload"].get("message") == "wire-test-finished":
                        break
                else:
                    raise AssertionError("WebSocket did not deliver the test completion marker")
                assert any(event["type"] == "telemetry.tick" and event["payload"]["cuRemaining"] == 73.625
                           for event in events), events
                text = response.text + logs.text + json.dumps(events, ensure_ascii=False)
                if failure == "assignment":
                    assert "HTTP 503" in response.json()["detail"]
                    assert "QUOTA_DENIED_REQUESTED_VARIANTS" in response.json()["detail"]
                    assert not opened and not releases
                else:
                    assert opened == [uri] and releases == ["GET", "POST"]
                    for channel in (response.text, logs.text, json.dumps(events, ensure_ascii=False)):
                        assert all(word in channel for word in ("dryrun=false", "HTTP 403", "PERMISSION_DENIED"))
                        assert "accounts.google.com" not in channel
                    assert "复选框" in logs.text
                assert all(secret not in text for secret in secrets), text
                assert methods.count("POST") == 1, methods
        finally:
            client.portal.call(transport._http.aclose)
            transport._http = real_http


def test_diagnostic_sanitizer_removes_email_urls_and_colab_token_variants():
    sample = ('HTTP 503，outcome=QUOTA_DENIED_REQUESTED_VARIANTS, '
              'someone+debug@example.test '
              'X-Colab-Runtime-Proxy-Token="two word token", '
              'X-Goog-Colab-Token=private-xsrf, Authorization: Bearer private-access; '
              'csrf_token=private-csrf wss://test.prod.colab.dev/channel?ref=private-parameter')
    result = sanitize_log(sample)
    assert "HTTP 503" in result and "QUOTA_DENIED_REQUESTED_VARIANTS" in result
    assert all(word not in result for word in (
        "someone", "example.test", "two word token", "private-xsrf", "private-access",
        "private-csrf", "private-parameter", "test.prod.colab.dev",
    ))
    assert sanitize_log(result) == result


def test_cancel_route_releases_exact_late_assignment_and_status_remains_fast(tmp_path, monkeypatch):
    async def scenario():
        app = create_app(state_dir=tmp_path)
        auth, provider = app.state.auth, app.state.runtime.provider
        allocating = asyncio.Event()
        permit_reply = asyncio.Event()
        account_probe = asyncio.Event()
        used_hashes = set()
        released = []

        async def access_token():
            return "fixture-only-token"

        async def auth_status():
            return {"authenticated": True}

        async def stopped_before_mount(*, include_drive):
            raise AssertionError("mount/telemetry must not run after cancellation")

        async def remote(request):
            assert request.url.host == "colab.research.google.com"
            path, method = request.url.path, request.method
            if path.endswith("/ccu-info"):
                account_probe.set()
                return httpx.Response(200, json={"currentBalance": 99, "consumptionRateHourly": 0,
                                                 "assignmentsCount": 0})
            if path.endswith("/assignments"):
                return httpx.Response(200, json={"assignments": []})
            if path.endswith("/assign"):
                used_hashes.add(request.url.params["nbh"])
                if method == "GET":
                    return httpx.Response(200, json={"token": "test-xsrf"})
                allocating.set()
                await permit_reply.wait()
                return httpx.Response(200, json={"endpoint": "owned-only", "accelerator": "L4",
                                                "runtimeProxyInfo": {"url": "https://example.prod.colab.dev",
                                                                     "token": "fixture-proxy"}})
            assert path.endswith("/unassign/owned-only"), path
            if method == "GET":
                return httpx.Response(200, json={"token": "test-release-xsrf"})
            released.append(path)
            return httpx.Response(200, json={})

        monkeypatch.setattr(auth, "access_token", access_token)
        monkeypatch.setattr(auth, "status", auth_status)
        monkeypatch.setattr(provider, "_stats", stopped_before_mount)
        monkeypatch.setattr("bettercolab_backend.provider.shutil.which", lambda name: name)
        async with httpx.AsyncClient(transport=httpx.MockTransport(remote)) as provider_http:
            provider._http = provider_http
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1:8765") as local:
                waiting = asyncio.create_task(local.post("/api/v1/colab/connect", json={"gpuTier": "L4"}))
                await asyncio.wait_for(allocating.wait(), timeout=2)
                read = await asyncio.wait_for(local.get("/api/v1/colab/status"), timeout=0.5)
                assert read.json()["state"] == "connecting"
                assert read.json()["cuRemaining"] == 99
                canceled = asyncio.create_task(local.post("/api/v1/colab/disconnect"))
                # Do not release the mock POST until the route has accepted
                # cancellation. This intentionally places the side effect late.
                async with asyncio.timeout(2):
                    while app.state.runtime._release_task is None:
                        await asyncio.sleep(0)
                permit_reply.set()
                answers = await asyncio.wait_for(asyncio.gather(canceled, waiting), timeout=2)
                assert [r.json()["state"] for r in answers] == ["disconnected", "disconnected"]
                assert len(used_hashes) == 1
                assert released == ["/tun/m/unassign/owned-only"]
                assert account_probe.is_set()
                assert provider._runtime is None
                assert (await local.get("/api/v1/colab/status")).json()["state"] == "disconnected"
                # Lifespan is not run by ASGITransport; stop the background
                # account refresh task started by the final status request.
                await app.state.runtime.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("result", ["metadata", "cancel", "bad-request", "challenge", "timeout", "no-browser"])
def test_desktop_drive_requires_current_confirmation(tmp_path, monkeypatch, result):
    """The click resumes propagation only. It never marks Drive mounted."""
    from bettercolab_backend import drive_auth

    async def scenario():
        app = create_app(state_dir=tmp_path)
        manager = app.state.runtime
        provider = manager.provider
        opened = asyncio.Event()
        calls, releases = [], []
        secret = "secret-never-echo"
        uri = "https://accounts.google.com/consent?secret=" + secret
        challenge = {"success": False, "unauthorized_redirect_uri": uri}

        async def token():
            return secret

        async def browser(link):
            assert link == uri
            opened.set()
            if result == "no-browser":
                raise OSError("no default browser")

        async def stats():
            return {"gpuName": "NVIDIA T4", "vramTotalGb": 15}

        async def mount(confirmation):
            await provider._drive_authorize(provider._current(), confirmation)
            assert not provider.auth.drive_mounted
            provider.auth.drive_mounted = True  # stand-in for the kernel probe

        async def probe():
            assert provider.auth.drive_mounted

        def reply(request):
            path = request.url.path
            if path.endswith("/ccu-info"):
                return httpx.Response(200, json={"currentBalance": 90, "consumptionRateHourly": 0})
            if path.endswith("/assignments"):
                return httpx.Response(200, json={"assignments": []})
            if path.endswith("/assign"):
                return httpx.Response(200, json={"endpoint": "ours", "runtimeProxyInfo": {
                    "url": "https://test.prod.colab.dev", "token": secret}})
            if path.endswith("/unassign/ours"):
                releases.append(request.method)
                return httpx.Response(200, json={"token": secret})
            assert path.endswith("/credentials-propagation/ours")
            dry = request.url.params["dryrun"]
            calls.append((request.method, dry))
            if request.method == "GET":
                return httpx.Response(200, json={"token": secret})
            if dry == "true" or result == "challenge":
                return httpx.Response(200, json=challenge)
            if result == "bad-request":
                return httpx.Response(400, json={"error": {"message": uri}})
            return httpx.Response(200, json={"opaque": secret, "additionalData": {"url": uri}})

        monkeypatch.setattr("bettercolab_backend.provider.shutil.which", lambda cmd: cmd)
        monkeypatch.setattr(provider.auth, "access_token", token)
        monkeypatch.setattr(provider.auth, "approve_drive", browser)
        monkeypatch.setattr(provider, "_wait_first_stats", stats)
        monkeypatch.setattr(provider, "_mount", mount)
        monkeypatch.setattr(provider, "_probe_forward", probe)
        monkeypatch.setattr(provider, "telemetry", stats)
        monkeypatch.setattr(drive_auth, "_RETRY_DELAYS", (0,))
        if result == "timeout":
            monkeypatch.setattr(drive_auth, "_CONSENT_TIMEOUT", .3)

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765/api/v1/colab/"
        ) as local:
            provider._http = http
            task = asyncio.create_task(local.post("connect", json={"gpuTier": "T4", "manualDrive": True}))
            await asyncio.wait_for(opened.wait(), 2)
            status = (await local.get("status")).json()
            assert status["state"] == "connecting"
            prompt = {"promptId": status["drivePromptId"]}
            assert (await local.post("drive-browser", json={"promptId": "0"*32})).status_code == 409
            response = await local.post("drive-browser", json=prompt)
            assert response.status_code == 200 and secret not in response.text
            assert response.headers["cache-control"] == "no-store"
            ticket = response.json()["ticket"]
            assert ticket != prompt["promptId"]
            assert 0 < response.json()["remainingSeconds"] <= 150
            page = "drive-browser/" + ticket
            headers = {"Sec-Fetch-Site": "none", "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
            assert (await local.get(page)).status_code == 403
            assert (await local.get(page, headers={**headers, "Sec-Fetch-Site": "cross-site"})).status_code == 403
            assert (await local.get("drive-browser/" + prompt["promptId"], headers=headers)).status_code == 410
            redirect = await local.get(page, headers=headers)
            assert redirect.status_code == 303 and redirect.headers["location"] == uri
            assert redirect.headers["referrer-policy"] == "no-referrer"
            assert redirect.headers["cache-control"] == "no-store" and not redirect.content
            assert (await local.post("drive-browser", json={**prompt, "reopen": True})).json()["requested"] is False
            if result in ("metadata", "no-browser"):
                manager._confirmation._retry_at = 0
                reopened = await local.post("drive-browser", json={**prompt, "reopen": True})
                assert reopened.json()["ticket"] == ticket
                assert reopened.json()["requested"] == (result == "metadata")
            assert (await local.post("drive-confirm", json={"promptId": "0"*32})).status_code == 409
            assert not task.done() and calls == [("GET", "true"), ("POST", "true")]
            if result == "cancel":
                await local.post("disconnect")
            elif result != "timeout":
                assert (await local.post("drive-confirm", json=prompt)).status_code == 204
            response = await asyncio.wait_for(task, 2)
            assert (await local.get(page, headers=headers)).status_code == 410
            assert (await local.post("drive-browser", json=prompt)).status_code == 409
            assert (await local.post("drive-confirm", json=prompt)).status_code == 409
            assert "drivePromptId" not in (await local.get("status")).json()
            assert calls.count(("POST", "false")) == (0 if result in ("cancel", "timeout") else 1)
            if result in ("metadata", "no-browser"):
                assert response.json()["state"] == "connected"
                await local.post("disconnect")
            elif result != "cancel":
                assert response.status_code == 503
                assert {"challenge": "unauthorized_redirect_uri", "timeout": "超时",
                        "bad-request": "HTTP 400"}[result] in response.text
            assert releases == ["GET", "POST"]
            assert not provider.auth.drive_mounted
            assert secret not in response.text + str(app.state.hub.logs()) + str(status)
            await manager.stop()

    asyncio.run(scenario())
