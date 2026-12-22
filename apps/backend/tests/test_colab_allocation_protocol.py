"""Offline protocol transcripts. No real credentials or GPU allocation."""
import asyncio
import json
import re

import httpx
import pytest

from bettercolab_backend.auth import ProviderError
from bettercolab_backend.provider import ColabProvider, Runtime


class Auth:
    drive_mounted = False

    async def access_token(self):
        return "synthetic-bearer"

    async def status(self):
        return {"authenticated": True}


CCU = {"currentBalance": 198.688, "consumptionRateHourly": 0, "assignmentsCount": 0}
SECRET = "synthetic-private-value"
ENDPOINT = {"endpoint": "our-endpoint", "runtimeProxyInfo": {
    "url": "https://test.prod.colab.dev/", "token": SECRET}, "outcome": "SUCCESS"}


def response(status, data):
    return httpx.Response(status, text=")]}'\n" + json.dumps(data))


def test_official_wire_shape_and_success(tmp_path):
    async def run():
        for gpu, accel, shape in [("A100_40G", "A100", "hm"), ("A100_80G", "A100", "hm"),
                                   ("L4", "L4", None), ("AUTO", None, "hm"), ("G4","G4","hm"),
                                   ("H100","H100","hm"), ("T4","T4","hm")]:
            nbh = []
            def handler(req):
                assert req.url.path == "/tun/m/assign" and req.url.params["authuser"] == "0"
                assert req.headers["x-colab-client-agent"] == "colab-cli"
                assert req.headers["authorization"] == "Bearer synthetic-bearer"
                assert req.headers["accept"] == "application/json"
                assert req.url.params["variant"] == "GPU"
                assert req.url.params.get("accelerator") == accel
                assert req.url.params.get("shape") == shape
                nbh.append(req.url.params["nbh"])
                if req.method == "GET":
                    return response(200, {"nbh": nbh[0], "token": "test-xsrf"})
                assert req.method == "POST"
                assert req.content == b"{}" and req.headers["content-length"] == "2"
                assert "content-type" not in req.headers
                assert req.headers["x-goog-colab-token"] == "test-xsrf"
                return response(200, ENDPOINT)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = ColabProvider(Auth(), tmp_path, client=client)
                assert (await p._allocate(gpu, True)).endpoint == "our-endpoint"
                assert nbh[0] == nbh[1] and re.fullmatch(r"[a-f0-9_]{36}\.{8}", nbh[0])
    asyncio.run(run())


@pytest.mark.parametrize("status,data,expected", [
    (503, {"outcome":"QUOTA_DENIED_REQUESTED_VARIANTS", "message":SECRET}, "outcome=QUOTA_DENIED_REQUESTED_VARIANTS"),
    (503, {"error":{"status":"RESOURCE_EXHAUSTED","errors":[{"reason":"quotaExceeded"}]}}, "reason=quotaExceeded"),
    (403, {"error":{"message":"insufficient authentication scopes https://x/?token="+SECRET,
                    "details":[{"reason":"ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}, "reason=ACCESS_TOKEN_SCOPE_INSUFFICIENT"),
    (412, {"error":"Too many assignments "+SECRET}, "并发实例"),
    (200, {"outcome":"DENYLISTED", "message":SECRET}, "outcome=DENYLISTED"),
    (200, {"outcome":"TOKEN_"+SECRET, "reason":"foo@example.com?x="+SECRET}, "已隐藏"),
    (503, {"error":{"message":"quota exceeded for foo@example.com?token="+SECRET}}, "配额"),
])
def test_terminal_denials_fast_fail_and_do_not_leak(tmp_path, status, data, expected):
    async def run():
        calls = []
        def handler(req):
            calls.append(req.method)
            if req.method == "GET":
                return response(200, {"token":SECRET})
            return response(status, data)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            with pytest.raises(ProviderError) as exc:
                await asyncio.wait_for(p._allocate("L4", False), timeout=.5)
            text = str(exc.value)
            assert f"HTTP {status}" in text and expected in text
            assert SECRET not in text and "@" not in text and "?" not in text
            assert calls == ["GET", "POST"] and p._pending_request is None
    asyncio.run(run())


@pytest.mark.parametrize("extra,listed,diagnostic", [
    ({"eligibleGpus": ["L4", "T4"]}, [], "资格"),
    ({"ineligibleGpus": ["A100"]}, [], "资格"),
    ({"assignmentsCount": 1}, [], "已有 1 个实例"),
    ({}, [{"endpoint":"someone-elses-endpoint","token":SECRET}], "已有 1 个实例"),
    ({"eligibleGpus":[]}, [], "资格"),
])
def test_preflight_refusals_never_assign_or_release(tmp_path, extra, listed, diagnostic):
    async def run():
        calls = []
        def handler(req):
            calls.append(req.url.path)
            assert req.method == "GET"
            if req.url.path == "/tun/m/ccu-info":
                return response(200, {**CCU, **extra})
            assert req.url.path == "/tun/m/assignments"
            return response(200, {"assignments":listed})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            with pytest.raises(ProviderError, match=diagnostic):
                await p._preflight("A100_40G")
            assert not any(x.endswith("/assign") or "unassign" in x for x in calls)
    asyncio.run(run())


def test_cancel_during_post_captures_the_returned_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr("bettercolab_backend.provider.shutil.which", lambda _: "/test/ssh")
    async def run():
        started, finish = asyncio.Event(), asyncio.Event()
        calls, logs, accounts = [], [], []
        async def handle(req):
            path = req.url.path
            calls.append((req.method, path))
            if path == "/tun/m/ccu-info":
                return response(200, CCU)
            if path == "/tun/m/assignments":
                return response(200, {"assignments":[]})
            if path == "/tun/m/assign":
                if req.method == "GET":
                    return response(200, {"token": SECRET})
                started.set()
                await finish.wait()
                return response(200, ENDPOINT)
            assert path == "/tun/m/unassign/our-endpoint"
            return response(200, {"token":SECRET} if req.method == "GET" else {})
        async def log(line): logs.append(line)
        async def balance(value): accounts.append(value)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p=ColabProvider(Auth(), tmp_path, client=client)
            p.set_observers(progress=log, account=balance)
            task=asyncio.create_task(p.connect("T4",False))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            await p.disconnect()  # idempotent
            assert calls[-2:] == [("GET","/tun/m/unassign/our-endpoint"),("POST","/tun/m/unassign/our-endpoint")]
            assert calls.count(calls[-1]) == 1 and accounts == [(198.688,0)]
            assert all(SECRET not in line for line in logs)
            assert p._runtime is p._pending_request is p._owned_endpoint is None
    asyncio.run(run())


def test_invalid_proxy_after_allocation_releases_only_confirmed_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr("bettercolab_backend.provider.shutil.which", lambda _: "/test/ssh")
    async def run():
        calls = []
        def handler(req):
            calls.append((req.url.path, req.method))
            if req.url.path.endswith("ccu-info"):
                return response(200,CCU)
            if req.url.path.endswith("assignments"):
                return response(200,{"assignments":[]})
            if req.url.path.endswith("/assign"):
                if req.method == "GET":
                    return response(200,{"token":SECRET})
                return response(200, {"endpoint":"our-only-ep","runtimeProxyInfo":{"token":SECRET,"url":"https://invalid.test/?"+SECRET}})
            assert req.url.path == "/tun/m/unassign/our-only-ep"
            return response(200,{"token":SECRET})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            with pytest.raises(ProviderError, match="地址") as exc:
                await p.connect("L4", False)
            assert SECRET not in str(exc.value)
            assert calls[-1] == ("/tun/m/unassign/our-only-ep","POST")
    asyncio.run(run())


def test_503s_bound_retry_and_keep_first_diagnostic_if_reconciliation_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("BETTERCOLAB_UNCERTAIN_GRACE", "0.01")
    async def run():
        for fail_get in (False, True):
            steps, logs = [], []
            async def log(s): logs.append(s)
            def handler(req):
                steps.append(req.method)
                if req.url.path.endswith("/ccu-info"):
                    return response(200, CCU)
                if req.url.path.endswith("/assignments"):
                    return response(200, {"assignments": []})
                if req.method == "GET":
                    if len(steps) > 1 and fail_get:
                        return response(401, {"message":SECRET})
                    return response(200, {"token":SECRET})
                return response(503, {"error":{"status":"UNAVAILABLE","message":SECRET}})
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = ColabProvider(Auth(),tmp_path,client=client)
                p.set_observers(progress=log)
                with pytest.raises(ProviderError) as exc:
                    await asyncio.wait_for(p._allocate("L4", False), 2)
                assert steps.count("POST") == (1 if fail_get else 2)
                assert exc.value.status_code == 503 and "status=UNAVAILABLE" in str(exc.value)
                assert all(SECRET not in x for x in logs+[str(exc.value)])
    asyncio.run(run())


@pytest.mark.parametrize("denial,expected", [
    ({"outcome": "DENYLISTED"}, "DENYLISTED"),
    ({"success": False}, "未确认释放"),
])
def test_release_200_denial_keeps_owned_handle_for_retry(tmp_path, denial, expected):
    async def run():
        calls = []
        def handle(req):
            assert req.url.path == "/tun/m/unassign/our-only-endpoint"
            calls.append(req.method)
            if req.method == "GET":
                return response(200, {"token":SECRET})
            if calls.count("POST") == 1:
                return response(200, {**denial, "message": SECRET})
            return response(200, {})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p=ColabProvider(Auth(),tmp_path,client=client)
            p._owned_endpoint = "our-only-endpoint"
            with pytest.raises(ProviderError, match=expected) as exc:
                await p.disconnect()
            assert SECRET not in str(exc.value) and p._owned_endpoint == "our-only-endpoint"
            await p.disconnect()
            assert p._owned_endpoint is None and calls == ["GET","POST","GET","POST"]
    asyncio.run(run())


def test_ambiguous_post_timeout_is_reconciled_for_same_hash_only(tmp_path, monkeypatch):
    monkeypatch.setattr("bettercolab_backend.provider.shutil.which", lambda _: "/test/ssh")
    async def run():
        calls = []
        def handle(req):
            path = req.url.path
            if path.endswith("ccu-info"):
                return response(200,CCU)
            if path.endswith("assignments"):
                return response(200,{"assignments":[]})
            if path == "/tun/m/assign":
                calls.append((req.method,req.url.params["nbh"]))
                if len(calls) == 1:
                    return response(200,{"token":SECRET})
                if req.method == "POST":
                    raise httpx.ReadTimeout("secret " + SECRET)
                return response(200, ENDPOINT)
            assert path == "/tun/m/unassign/our-endpoint"
            return response(200, {"token":SECRET})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p=ColabProvider(Auth(),tmp_path,client=client)
            async def reject(**kw):
                raise ProviderError("offline test")
            p._stats=reject
            with pytest.raises(ProviderError,match="offline test"):
                await p.connect("L4",False)
            assert len(set(nbh for _,nbh in calls)) == 1
            assert [method for method,_ in calls] == ["GET","POST","GET"]
            assert p._runtime is p._pending_request is p._owned_endpoint is None
    asyncio.run(run())


def test_cold_kernel_transients_then_success_keep_same_runtime(tmp_path, monkeypatch):
    """Exercise actual HTTP and WS error classification, not just a mocked retry method."""
    from contextlib import asynccontextmanager
    from bettercolab_backend import provider as mod

    monkeypatch.setattr(mod.shutil, "which", lambda cmd: "/fixture/ssh")
    monkeypatch.setattr(mod, "_KERNEL_RETRY_DELAY", .005)
    monkeypatch.delenv("BETTERCOLAB_KERNEL_READY_TIMEOUT", raising=False)
    kernels, sockets, stages, messages, releases, grants = [], [], [], [], [], []
    gpu = {"gpuName": "NVIDIA L4", "vramTotalGb": 22.5}

    def handle(req):
        path = req.url.path
        if path == "/tun/m/ccu-info":
            return response(200, CCU)
        if path == "/tun/m/assignments":
            return response(200, {"assignments": []})
        if path == "/tun/m/assign":
            if req.method == "POST":
                grants.append(req.url.params["nbh"])
                return response(200, ENDPOINT)
            return response(200, {"token": SECRET})
        if path.startswith("/tun/m/unassign/"):
            releases.append((req.method, path))
            return response(200, {"token": SECRET} if req.method == "GET" else {})
        assert req.url.host == "test.prod.colab.dev" and path == "/api/kernels"
        kernels.append(req.method)
        if len(kernels) == 1:
            raise httpx.ConnectError("test-only connect failure", request=req) from ConnectionRefusedError()
        if len(kernels) == 2:
            return httpx.Response(503)
        return httpx.Response(201, json={"id": "kernel-1"})

    class Socket:
        async def send(self, wire):
            mid = json.loads(wire)["header"]["msg_id"]
            self.frames = iter(
                json.dumps({"parent_header": {"msg_id": mid}, "msg_type": kind, "content": body})
                for kind, body in (("stream", {"name": "stdout", "text": json.dumps(gpu) + "\n"}),
                                   ("execute_reply", {"status": "ok"}),
                                   ("status", {"execution_state": "idle"}))
            )

        async def recv(self):
            return next(self.frames)

    @asynccontextmanager
    async def ws(*_args, **_kwargs):
        sockets.append(True)
        if len(sockets) == 1:
            raise TimeoutError("synthetic slow handshake: " + SECRET)
        yield Socket()

    monkeypatch.setattr(mod, "ws_connect", ws)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            async def progress(s):
                messages.append(s)
            async def mount(confirmation=None):
                stages.append("drive")
            async def probe():
                stages.append("ssh")
            async def sample():
                stages.append("telemetry")
                return {**gpu, "cuRemaining": CCU["currentBalance"]}

            p.set_observers(progress=progress)
            monkeypatch.setattr(p, "_mount", mount)
            monkeypatch.setattr(p, "_probe_forward", probe)
            monkeypatch.setattr(p, "telemetry", sample)
            result = await asyncio.wait_for(p.connect("L4", False), 2)
            assert result["gpuName"] == "NVIDIA L4"
            assert len(grants) == 1 and len(kernels) >= 3 and len(sockets) == 2
            assert stages == ["drive", "ssh", "telemetry"] and not releases
            assert any("内核" in msg and "继续" in msg for msg in messages)
            assert all(SECRET not in msg for msg in messages)
            assert p._runtime.endpoint == ENDPOINT["endpoint"]
            await p.disconnect()
            assert releases == [(m, "/tun/m/unassign/our-endpoint") for m in ("GET", "POST")]
    asyncio.run(run())


def _control_transport_for_new_runtime(released):
    def handle(req):
        path = req.url.path
        if path.endswith("/ccu-info"):
            return response(200, CCU)
        if path.endswith("/assignments"):
            return response(200, {"assignments": []})
        if path.endswith("/assign"):
            return response(200, {"token": SECRET} if req.method == "GET" else ENDPOINT)
        assert path == "/tun/m/unassign/our-endpoint"
        released.append(req.method)
        return response(200, {"token": SECRET} if req.method == "GET" else {})
    return httpx.MockTransport(handle)


@pytest.mark.parametrize("terminal", ["invalid-runtime-response", "wrong-gpu"])
def test_first_stats_terminal_failure_releases_once_without_retry(tmp_path, monkeypatch, terminal):
    from bettercolab_backend import provider as mod

    monkeypatch.setattr(mod.shutil, "which", lambda cmd: "/fixture/ssh")
    checks, released = [], []

    async def run():
        async with httpx.AsyncClient(transport=_control_transport_for_new_runtime(released)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            async def execute(_src, *, slot, timeout, **_kw):
                assert slot == "telemetry"
                checks.append(timeout)
                if terminal == "invalid-runtime-response":
                    return "bad metrics"
                return json.dumps({"gpuName": "NVIDIA A100", "vramTotalGb": 40})
            monkeypatch.setattr(p, "_execute", execute)
            with pytest.raises(ProviderError):
                await asyncio.wait_for(p.connect("A100_80G", False), 2)
            assert len(checks) == 1 and 25 <= checks[0] <= 30
            assert released == ["GET", "POST"] and p._runtime is None
    asyncio.run(run())


def test_cancel_hanging_60s_post_reconciles_same_nbh_without_waiting_for_reply(tmp_path, monkeypatch):
    from bettercolab_backend import provider as mod

    monkeypatch.setattr(mod.shutil, "which", lambda cmd: "/fixture/ssh")
    monkeypatch.setenv("BETTERCOLAB_ASSIGN_TIMEOUT", "60")
    # Keep the suite fast but leave the actual outbound POST budget untouched.
    assert 3 <= mod._ASSIGN_CANCEL_GRACE <= 5
    monkeypatch.setattr(mod, "_ASSIGN_CANCEL_GRACE", .04)

    async def run():
        post_started, reply_allowed = asyncio.Event(), asyncio.Event()
        assigns, releases, lists = [], [], []
        async def handle(req):
            path = req.url.path
            if path.endswith("/ccu-info"):
                return response(200, CCU)
            if path.endswith("/assignments"):
                # Only read once during preflight; never infer ownership by listing.
                lists.append(True)
                return response(200, {"assignments": []})
            if path == "/tun/m/assign":
                assigns.append((req.method, req.url.params["nbh"]))
                if req.method == "POST":
                    assert req.extensions["timeout"]["read"] == 60
                    post_started.set()
                    await reply_allowed.wait()
                    return response(200, ENDPOINT)
                if post_started.is_set():
                    # Google created our instance, but its POST reply is still in flight.
                    return response(200, {**ENDPOINT, "nbh": req.url.params["nbh"]})
                return response(200, {"token": SECRET})
            assert path == "/tun/m/unassign/our-endpoint"
            releases.append(req.method)
            return response(200, {"token": SECRET} if req.method == "GET" else {})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            connecting = asyncio.create_task(p.connect("L4", False))
            try:
                await asyncio.wait_for(post_started.wait(), 1)
                connecting.cancel()
                done, _ = await asyncio.wait({connecting}, timeout=1)
                assert connecting in done, "Cancel waited for the 60-second allocation POST"
                with pytest.raises(asyncio.CancelledError):
                    await connecting
                assert [m for m, _ in assigns] == ["GET", "POST", "GET"]
                assert len({nbh for _, nbh in assigns}) == 1
                assert releases == ["GET", "POST"] and len(lists) == 1
            finally:
                reply_allowed.set()
                await asyncio.gather(connecting, return_exceptions=True)
            # A late POST must not resurrect an already released assignment.
            await asyncio.sleep(0)
            await p.disconnect()
            assert p._runtime is p._owned_endpoint is p._pending_request is None
            assert releases == ["GET", "POST"]

    asyncio.run(run())


def test_http_deadline_excludes_time_spent_obtaining_access_token(tmp_path):
    class SlowAuth(Auth):
        async def access_token(self):
            await asyncio.sleep(.09)
            return await super().access_token()

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response(200, CCU))) as client:
            p = ColabProvider(SlowAuth(), tmp_path, client=client)
            raw = await p._google("GET", "/tun/m/ccu-info", timeout=.03)
            assert raw == CCU
    asyncio.run(run())


@pytest.mark.parametrize("drop_during_grace", [False, True], ids=["post-still-hanging", "late-timeout-in-grace"])
def test_cancel_without_visible_endpoint_keeps_pending_until_own_nbh_resolves(tmp_path, monkeypatch, drop_during_grace):
    from bettercolab_backend import provider as mod

    monkeypatch.setattr(mod.shutil, "which", lambda name: "/fixture/ssh")
    monkeypatch.setattr(mod, "_ASSIGN_CANCEL_GRACE", .02)
    async def run():
        started, finish_post, visible = asyncio.Event(), asyncio.Event(), asyncio.Event()
        drop = asyncio.Event()
        assigns, released = [], []
        async def handle(req):
            path = req.url.path
            if path.endswith("/ccu-info"):
                return response(200, CCU)
            if path.endswith("/assignments"):
                return response(200, {"assignments": []})
            if path == "/tun/m/assign":
                assigns.append((req.method, req.url.params["nbh"]))
                if req.method == "POST":
                    started.set()
                    if drop_during_grace:
                        await drop.wait()
                        raise httpx.ReadTimeout("upstream dropped the assignment reply", request=req)
                    await finish_post.wait()
                    return response(200, ENDPOINT)
                return response(200, {"nbh": req.url.params["nbh"],
                                      **(ENDPOINT if visible.is_set() else {"token": SECRET})})
            assert path == "/tun/m/unassign/our-endpoint"
            released.append(req.method)
            return response(200, {"token": SECRET} if req.method == "GET" else {})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            task = asyncio.create_task(p.connect("L4", False))
            try:
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                await asyncio.sleep(0)  # Deliver cancellation to the shielded POST waiter.
                drop.set()              # A lost POST response is still an uncertain assignment.
                done, _ = await asyncio.wait({task}, timeout=1)
                assert task in done, "Uncertain cancellation must not wait for the whole POST"
                with pytest.raises((ProviderError, asyncio.CancelledError)):
                    await task
                assert p._pending_request and not released
                with pytest.raises(ProviderError):
                    await p.connect("T4", False)
                assert [method for method, _ in assigns].count("POST") == 1
                visible.set()
                await p.disconnect()
                assert released == ["GET", "POST"]
                assert len({nbh for _, nbh in assigns}) == 1
                assert p._pending_request is p._owned_endpoint is None
            finally:
                drop.set()
                finish_post.set()
                await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


@pytest.mark.parametrize("override", [None, "83"])
def test_assignment_and_read_http_budgets(tmp_path, monkeypatch, override):
    if override is None:
        monkeypatch.delenv("BETTERCOLAB_ASSIGN_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("BETTERCOLAB_ASSIGN_TIMEOUT", override)
    timeouts = {}
    def handle(req):
        path = req.url.path
        timeouts[req.method, path] = req.extensions["timeout"]["read"]
        if path.endswith("/ccu-info"):
            return response(200, CCU)
        if path.endswith("/assignments"):
            return response(200, {"assignments": []})
        if path == "/tun/m/assign":
            return response(200, {"token": SECRET} if req.method == "GET" else ENDPOINT)
        assert path == "/tun/m/unassign/our-endpoint"
        return response(200, {"token": SECRET} if req.method == "GET" else {})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            await p._preflight("L4")
            await p._allocate("L4", False)
            await p.disconnect()
            assert timeouts.pop(("POST", "/tun/m/assign")) == (60 if override is None else 83)
            assert set(timeouts) == {("GET", "/tun/m/ccu-info"), ("GET", "/tun/m/assignments"),
                                     ("GET", "/tun/m/assign"), ("GET", "/tun/m/unassign/our-endpoint"),
                                     ("POST", "/tun/m/unassign/our-endpoint")}
            assert all(15 <= value <= 30 for value in timeouts.values())
    asyncio.run(run())

@pytest.mark.parametrize("cancel", [False, True], ids=["ready-deadline", "user-cancel"])
def test_waiting_for_first_kernel_has_total_deadline_and_can_be_canceled(tmp_path, monkeypatch, cancel):
    from bettercolab_backend import provider as mod

    monkeypatch.setattr(mod.shutil, "which", lambda cmd: "/fixture/ssh")
    monkeypatch.setenv("BETTERCOLAB_KERNEL_READY_TIMEOUT", "120" if cancel else ".08")
    async def run():
        started, interrupted, released = asyncio.Event(), asyncio.Event(), []
        async with httpx.AsyncClient(transport=_control_transport_for_new_runtime(released)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            async def waiting(**_kwargs):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    interrupted.set()
            monkeypatch.setattr(p, "_stats", waiting)
            t = asyncio.create_task(p.connect("L4", False))
            await asyncio.wait_for(started.wait(), 1)
            if cancel:
                t.cancel()
            done, _ = await asyncio.wait({t}, timeout=1)
            try:
                assert t in done, "No bounded cold-start deadline/cancellation"
                if cancel:
                    with pytest.raises(asyncio.CancelledError):
                        await t
                else:
                    with pytest.raises(ProviderError, match="内核"):
                        await t
            finally:
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
            assert interrupted.is_set() and released == ["GET", "POST"]
            assert p._runtime is p._owned_endpoint is None

    asyncio.run(run())


DRIVE_URL = "https://accounts.google.com/consent?code=hidden-code&email=private@example.org"
CHALLENGE = {"success": False, "unauthorized_redirect_uri": DRIVE_URL, "message": SECRET}


@pytest.mark.parametrize("mode", ["approved", "browser", "renew", "pending", "cancel", "no-mount", "metadata", "empty-redirect"])
def test_drive_mount_protocol_and_release(tmp_path, monkeypatch, mode):
    """Exercise the real kernel hook, release path and multipart transport."""
    from contextlib import asynccontextmanager
    from bettercolab_backend import provider, drive_auth

    monkeypatch.setattr(provider.shutil, "which", lambda cmd: "/fixture/ssh")
    monkeypatch.setattr(drive_auth, "_RETRY_DELAYS", (0, 0))
    calls, released, opened, logs, replies = [], [], [], [], []
    control = _control_transport_for_new_runtime(released)

    async def handle(req):
        path = req.url.path
        if path == "/api/kernels":
            return httpx.Response(201, json={"id": "mount"})
        if path == "/api/kernels/mount/interrupt":
            assert mode == "cancel"
            return httpx.Response(204)
        if "credentials-propagation" not in path:
            return await control.handle_async_request(req)
        assert path == "/tun/m/credentials-propagation/our-endpoint"
        query = dict(req.url.params)
        dry = query.pop("dryrun")
        assert query == {"authuser": "0", "authtype": "dfs_ephemeral", "version": "2",
                         "record": "false", "propagate": "true"}
        calls.append((req.method, dry))
        token = f"grant-{calls.count(('GET', 'true'))}"
        if req.method == "GET":
            return response(200, {"token": token})
        assert req.headers["X-Goog-Colab-Token"] == token
        assert b'name="file_id"' in req.content and b"filename=" not in req.content
        if dry == "true":
            return response(200, {"success": True} if mode == "approved" else CHALLENGE)
        assert opened or mode == "approved"
        if mode == "pending" or (mode == "renew" and token == "grant-1"):
            return response(200, CHALLENGE)
        if mode in ("metadata", "no-mount"):
            return response(200, {"extra": {"opaque": SECRET}, "message": DRIVE_URL})
        if mode == "empty-redirect":
            return response(200, {"unauthorized_redirect_uri": "", "opaque": SECRET})
        return httpx.Response(200) if mode == "browser" else response(200, {"success": True})

    class Socket:
        async def send(self, text):
            msg = json.loads(text)
            if msg["header"]["msg_type"] == "input_reply":
                replies.append(msg["content"]["value"])
                return
            assert "MyDrive" in msg["content"]["code"]
            assert "synthetic-bearer" not in text and SECRET not in text
            self.mid = msg["header"]["msg_id"]
            self.frames = iter([
                {"msg_type": "colab_request", "metadata": {"colab_msg_id": "dfs-1"},
                 "content": {"request": {"authType": "dfs_ephemeral"}}},
                {"msg_type": "stream", "content": {"name": "stdout", "text":
                    "" if mode == "no-mount" else "BETTERCOLAB_DRIVE_READY\n"}},
                {"msg_type": "execute_reply", "content": {"status": "ok"}},
                {"msg_type": "status", "content": {"execution_state": "idle"}},
            ])

        async def recv(self):
            return json.dumps({"parent_header": {"msg_id": self.mid}, **next(self.frames)})

    @asynccontextmanager
    async def ws(*args, **kwargs):
        yield Socket()

    monkeypatch.setattr(provider, "ws_connect", ws)

    async def run():
        started = asyncio.Event()

        async def approve(uri):
            opened.append(uri)
            started.set()
            if mode == "cancel":
                await asyncio.Future()

        async def observe(message):
            logs.append(message)

        async def stats():
            return {"gpuName": "Tesla T4", "vramTotalGb": 15}

        async def probe():
            assert auth.drive_mounted

        auth = Auth()
        auth.approve_drive = approve
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(auth, tmp_path, client=client)
            p.set_observers(progress=observe)
            p._wait_first_stats = p.telemetry = stats
            p._probe_forward = probe
            task = asyncio.create_task(p.connect("T4", False))
            if mode == "cancel":
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif mode in ("pending", "no-mount"):
                with pytest.raises(ProviderError) as err:
                    await task
                text = str(err.value)
                logs.append(text)
                if mode == "pending":
                    assert all(x in text for x in ("超时", "dryrun=false", "HTTP 200",
                                                   "unauthorized_redirect_uri", "账号", "复选框"))
                else:
                    assert "没有确认" in text
            else:
                await task
                assert auth.drive_mounted
                await p.disconnect()
            assert not auth.drive_mounted and p._runtime is p._owned_endpoint is None
            assert released == ["GET", "POST"]
            assert opened == ([] if mode == "approved" else [DRIVE_URL])
            if opened and mode != "cancel":
                assert any("浏览器" in s and "复选框" in s and "相同" in s for s in logs)
            expected = [("GET", "true"), ("POST", "true")]
            if mode != "cancel":
                expected += [("POST", "false")]
            if mode in ("pending", "renew"):
                expected += [("GET", "true"), ("POST", "false")]
            assert calls == expected
            assert replies == ([] if mode in ("pending", "cancel") else
                               [{"type": "colab_reply", "colab_msg_id": "dfs-1"}])
            assert all(x not in str(logs) for x in (SECRET, "grant-", "synthetic-bearer",
                                                     "https:", "hidden-code", "@example.org"))

    asyncio.run(run())


@pytest.mark.parametrize("status,body,expected", [
    (403, {"error": {"status": "PERMISSION_DENIED", "message": DRIVE_URL}}, "PERMISSION_DENIED"),
    (200, {"success": True, "error": "ACCESS_DENIED", "message": SECRET}, "ACCESS_DENIED"),
    (200, {"success": False, "message": DRIVE_URL}, "未确认授权"),
    (200, {"success": "false", "message": DRIVE_URL}, "未确认授权"),
    (200, {"success": True, "reason": "PERMISSION_DENIED"}, "PERMISSION_DENIED"),
    (200, {"success": True, "unauthorized_redirect_uri": DRIVE_URL}, "未确认授权"),
    (302, {}, "响应无效"),
    (204, {}, "响应无效"),
    (200, None, "响应无效"),
])
def test_drive_rejects_bad_propagation_ack(tmp_path, status, body, expected):
    def handle(req):
        if req.method == "GET":
            return response(200, {"token": SECRET})
        if req.url.params["dryrun"] == "true":
            return response(200, {"success": True})
        return response(status, body) if body is not None else httpx.Response(200, text=DRIVE_URL)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            async def unexpected(_uri):
                pytest.fail("unexpected consent request")
            p.auth.approve_drive = unexpected
            rt = Runtime("our-endpoint", "https://test.prod.colab.dev", SECRET, "T4", "T4")
            with pytest.raises(ProviderError) as exc:
                await p._drive_authorize(rt)
            text = str(exc.value)
            assert f"HTTP {status}" in text and "dryrun=false" in text and expected in text
            assert SECRET not in text and "@" not in text and "https" not in text

    asyncio.run(run())


@pytest.mark.parametrize("uri", [DRIVE_URL, "https://accounts.google.com:bad/?token=" + SECRET,
                                  "https://invalid.test/?code=" + SECRET, "https://x\\@accounts.google.com/"])
def test_drive_browser_failure_is_private(tmp_path, uri):
    from bettercolab_backend.auth import AuthManager

    attempted = []

    def browser(value):
        attempted.append(value)
        raise OSError(DRIVE_URL + SECRET)

    async def run():
        async with httpx.AsyncClient() as client:
            auth = AuthManager(tmp_path, browser=browser, client=client)
            with pytest.raises(ProviderError) as exc:
                await auth.approve_drive(uri)
            assert attempted == ([uri] if uri == DRIVE_URL else [])
            assert all(x not in str(exc.value) for x in (SECRET, "https", "@", "hidden-code"))

    asyncio.run(run())


@pytest.mark.parametrize("gpu,accel", [("A100_40G", "A100"), ("L4", "L4")])
def test_repeated_empty_503_actionable_only_after_reconciliation(tmp_path, gpu, accel, monkeypatch):
    monkeypatch.setenv("BETTERCOLAB_UNCERTAIN_GRACE", "0.01")
    calls = []
    checks = []

    def handle(req):
        if req.url.path.endswith(("/ccu-info", "/assignments")):
            assert req.method == "GET"
            checks.append(req.url.path)
            return response(200, CCU if req.url.path.endswith("/ccu-info") else {"assignments": []})
        calls.append((req.method, req.url.params["nbh"]))
        assert req.url.params["accelerator"] == accel and "shape" not in req.url.params
        return response(200, {"token": SECRET}) if req.method == "GET" else httpx.Response(503)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            with pytest.raises(ProviderError) as exc:
                await p._allocate(gpu, False)
            assert [m for m, _ in calls] == ["GET", "POST", "GET", "GET", "POST", "GET", "GET"]
            assert checks == ["/tun/m/ccu-info", "/tun/m/assignments"] * 2
            assert len({nbh for _, nbh in calls}) == 1
            assert exc.value.status_code == 503 and SECRET not in str(exc.value)
            assert all(s in str(exc.value) for s in ("连续两次 HTTP 503", "0 个实例", "0 CU/小时", "无需重置"))
            assert p._pending_request is p._owned_endpoint is p._uncertain_until is None

    asyncio.run(run())


@pytest.mark.parametrize("failure,stage", [
    ("stall", "GET dryrun=true"),
    ("invalid-grant", "GET dryrun=true"),
    ("denied", "POST dryrun=true"),
])
def test_drive_preflight_is_bounded_and_private(tmp_path, monkeypatch, failure, stage):
    from bettercolab_backend import drive_auth

    async def handle(req):
        assert req.url.params["dryrun"] == "true"
        if failure == "stall":
            await asyncio.Future()
        if failure == "invalid-grant":
            return response(200, {"token": "bad\n" + SECRET})
        if req.method == "GET":
            return response(200, {"token": SECRET})
        return response(403, {"error": "ACCESS_DENIED", "unauthorized_redirect_uri": DRIVE_URL})

    async def unexpected(_uri):
        pytest.fail("a failed preflight must not launch a browser")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            p.auth.approve_drive = unexpected
            rt = Runtime("our-endpoint", "https://test.prod.colab.dev", SECRET, "T4", "T4")
            with pytest.raises(ProviderError) as exc:
                await asyncio.wait_for(p._drive_authorize(rt), 1)
            text = str(exc.value)
            assert stage in text and SECRET not in text and "https" not in text and "@" not in text
            if failure == "stall":
                assert "超时" in text
            if failure == "denied":
                assert "HTTP 403" in text and "ACCESS_DENIED" in text and "unauthorized_redirect_uri" in text

    if failure == "stall":
        monkeypatch.setattr(drive_auth, "_CONSENT_TIMEOUT", .05)
    asyncio.run(run())


def test_connect_retries_transient_initial_telemetry_without_releasing(tmp_path, monkeypatch):
    from bettercolab_backend import provider as mod

    released, logs, telemetry_calls = [], [], []
    monkeypatch.setattr(mod.shutil, "which", lambda _: "/test/ssh")
    monkeypatch.setattr(mod, "_KERNEL_RETRY_DELAY", 0.01)

    def handle(req):
        path = req.url.path
        if path.endswith("/ccu-info"):
            return response(200, CCU)
        if path.endswith("/assignments"):
            return response(200, {"assignments": []})
        if path.endswith("/assign"):
            return response(200, {"nbh": req.url.params["nbh"], **ENDPOINT})
        if path.startswith("/tun/m/unassign/"):
            released.append(req.method)
            return response(200, {"token": "rel-xsrf"})
        raise AssertionError(path)

    async def first_stats():
        return {"gpuName": "Tesla T4", "vramTotalGb": 15.0}

    async def mount(confirmation=None):
        return None

    async def probe():
        return None

    async def telemetry():
        telemetry_calls.append(1)
        if len(telemetry_calls) == 1:
            raise mod._KernelNotReady("Colab Python 内核暂未及时响应。")
        return {
            "gpuName": "Tesla T4", "vramTotalGb": 15.0, "driveTotalGb": 100.0,
            "gpuTier": "T4", "cuRemaining": 198.5, "cuBurnRatePerHour": 1.9,
        }

    async def observe(message):
        logs.append(message)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            p.set_observers(progress=observe)
            monkeypatch.setattr(p, "_wait_first_stats", first_stats)
            monkeypatch.setattr(p, "_mount", mount)
            monkeypatch.setattr(p, "_probe_forward", probe)
            monkeypatch.setattr(p, "telemetry", telemetry)
            res = await p.connect("T4", False)
            assert res["gpuName"] == "Tesla T4"
            assert res["driveTotalGb"] == 100.0
            assert len(telemetry_calls) == 2
            assert released == []
            assert any("SSH 隧道已就绪" in msg for msg in logs)
            await p.disconnect()
            assert released == ["GET", "POST"]

    asyncio.run(run())


def test_execute_reuses_telemetry_kernel_on_timeout_and_refreshes_on_401(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from websockets.exceptions import InvalidStatus
    from bettercolab_backend import provider as mod

    monkeypatch.setattr(mod, "_KERNEL_RETRY_DELAY", 0.01)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: response(200, {}))) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            rt = Runtime("our-endpoint", "https://test.prod.colab.dev", "initial-proxy", "T4", "T4",
                         token_expires_at=9e12)
            p._runtime = rt
            p._kernel_ids["telemetry"] = "stale-telemetry-kid"
            p._kernel_ids["worker"] = "worker-kid"

            @asynccontextmanager
            async def slow_ws(*args, **kwargs):
                await asyncio.sleep(1.0)
                yield  # pragma: no cover

            monkeypatch.setattr(mod, "ws_connect", slow_ws)
            with pytest.raises(mod._KernelNotReady):
                await p._execute("print(1)", slot="telemetry", timeout=0.05)
            assert p._kernel_ids["telemetry"] == "stale-telemetry-kid"

            ws_calls = []

            class OkSocket:
                def __init__(self):
                    self.mid = None

                async def send(self, payload):
                    self.mid = json.loads(payload)["header"]["msg_id"]

                async def recv(self):
                    if not hasattr(self, "_i"):
                        self._i = 0
                    frames = [
                        {"msg_type": "stream", "content": {"name": "stdout", "text": "ok\n"}},
                        {"msg_type": "execute_reply", "content": {"status": "ok"}},
                        {"msg_type": "status", "content": {"execution_state": "idle"}},
                    ]
                    frame = frames[self._i]
                    self._i += 1
                    return json.dumps({"parent_header": {"msg_id": self.mid}, **frame})

            @asynccontextmanager
            async def auth_then_ok_ws(wire, **kwargs):
                ws_calls.append(wire)
                if len(ws_calls) == 1:
                    raise InvalidStatus(SimpleNamespace(status_code=401))
                yield OkSocket()

            refreshed = []

            async def refresh(runtime):
                refreshed.append(runtime.endpoint)
                runtime.proxy_token = "refreshed-proxy"

            monkeypatch.setattr(mod, "ws_connect", auth_then_ok_ws)
            monkeypatch.setattr(p, "_refresh", refresh)
            out = await p._execute("print('ok')", slot="worker", timeout=5.0)
            assert out == "ok\n"
            assert refreshed == ["our-endpoint"]
            assert len(ws_calls) == 2 and "refreshed-proxy" in ws_calls[1]

    asyncio.run(run())


def test_value_error_returns_sanitized_json_detail(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from bettercolab_backend.main import create_app

    app = create_app(state_dir=tmp_path)

    async def boom(*args, **kwargs):
        raise ValueError("缺少工作流 Bearer secret-token foo@example.com")

    monkeypatch.setattr(app.state.service, "verify", boom)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        resp = client.post("/api/v1/models/wan-2.1/verify", json={"variantId": "1.3b-bf16"})
        assert resp.status_code == 400
        body = resp.json()
        assert "缺少工作流" in body["detail"]
        assert "secret-token" not in body["detail"]
        assert "foo@example.com" not in body["detail"]


def test_execute_breaks_cleanly_after_execute_reply_if_idle_dropped(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from bettercolab_backend import provider as mod

    monkeypatch.setattr(mod, "_IDLE_GRACE_SECONDS", 0.05)

    class DroppedIdleSocket:
        def __init__(self):
            self.mid = None
            self._idx = 0

        async def send(self, payload):
            self.mid = json.loads(payload)["header"]["msg_id"]

        async def recv(self):
            if self._idx == 0:
                self._idx += 1
                return json.dumps({
                    "parent_header": {"msg_id": self.mid},
                    "msg_type": "stream",
                    "content": {"name": "stdout", "text": "hello-before-idle\n"},
                })
            if self._idx == 1:
                self._idx += 1
                return json.dumps({
                    "parent_header": {"msg_id": self.mid},
                    "msg_type": "execute_reply",
                    "content": {"status": "ok"},
                })
            await asyncio.sleep(5.0)
            return ""

    @asynccontextmanager
    async def fake_ws(*args, **kwargs):
        yield DroppedIdleSocket()

    monkeypatch.setattr(mod, "ws_connect", fake_ws)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: response(200, {}))) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            p._runtime = Runtime("our-endpoint", "https://test.prod.colab.dev", "proxy", "T4", "T4",
                                 token_expires_at=9e12)
            p._kernel_ids["worker"] = "worker-kid"
            out = await asyncio.wait_for(p._execute("print(1)", slot="worker", timeout=5.0), timeout=1.0)
            assert out == "hello-before-idle\n"

    asyncio.run(run())


def test_execute_evicts_kernel_on_dead_status(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from bettercolab_backend import provider as mod

    class DeadSocket:
        async def send(self, payload):
            pass

        async def recv(self):
            # 内核死亡广播常不带 parent_header.msg_id
            return json.dumps({
                "parent_header": {},
                "msg_type": "status",
                "content": {"execution_state": "dead"},
            })

    @asynccontextmanager
    async def fake_ws(*args, **kwargs):
        yield DeadSocket()

    monkeypatch.setattr(mod, "ws_connect", fake_ws)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: response(200, {}))) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            p._runtime = Runtime("our-endpoint", "https://test.prod.colab.dev", "proxy", "T4", "T4",
                                 token_expires_at=9e12)
            p._kernel_ids["worker"] = "worker-dead-kid"
            with pytest.raises(mod._KernelNotReady, match="重启或中断"):
                await p._execute("print(1)", slot="worker", timeout=5.0)
            assert "worker" not in p._kernel_ids

    asyncio.run(run())


def test_run_warms_brand_new_worker_kernel_and_recovers_missing_stdout(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from bettercolab_backend import provider as mod

    monkeypatch.setattr(mod, "_KERNEL_RETRY_DELAY", 0.01)
    created_kernels = []
    executed_codes = []

    def http_handler(req):
        if req.url.path.endswith("/api/kernels"):
            kid = f"worker-kid-{len(created_kernels) + 1}"
            created_kernels.append(kid)
            return httpx.Response(201, json={"id": kid})
        raise AssertionError(req.url)

    class SequenceSocket:
        def __init__(self, call_num):
            self.call_num = call_num
            self.frames = iter([])

        async def send(self, payload):
            req = json.loads(payload)
            mid = req["header"]["msg_id"]
            code = req["content"]["code"]
            executed_codes.append((self.call_num, code))
            if self.call_num == 1:
                # 首次新建内核 ZMQ slow-joiner 丢失 stdout 探针标记
                rows = [
                    ("execute_reply", {"status": "ok"}),
                    ("status", {"execution_state": "idle"}),
                ]
            elif "BETTERCOLAB_WORKER_READY" in code:
                rows = [
                    ("stream", {"name": "stdout", "text": "BETTERCOLAB_WORKER_READY\n"}),
                    ("execute_reply", {"status": "ok"}),
                    ("status", {"execution_state": "idle"}),
                ]
            else:
                rows = [
                    ("stream", {"name": "stdout", "text": "REAL_RESULT\n"}),
                    ("execute_reply", {"status": "ok"}),
                    ("status", {"execution_state": "idle"}),
                ]
            self.frames = iter(
                json.dumps({"parent_header": {"msg_id": mid}, "msg_type": kind, "content": body})
                for kind, body in rows
            )

        async def recv(self):
            return next(self.frames)

    ws_seq = [0]

    @asynccontextmanager
    async def fake_ws(*args, **kwargs):
        ws_seq[0] += 1
        yield SequenceSocket(ws_seq[0])

    monkeypatch.setattr(mod, "ws_connect", fake_ws)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            p._runtime = Runtime("our-endpoint", "https://test.prod.colab.dev", "proxy", "T4", "T4",
                                 token_expires_at=9e12)
            out = await p.run("print('REAL_RESULT')", timeout=5.0)
            assert out == "REAL_RESULT\n"
            assert created_kernels == ["worker-kid-1", "worker-kid-2"]
            assert p._kernel_ids["worker"] == "worker-kid-2"
            assert len(executed_codes) == 3

    asyncio.run(run())


def test_cancel_uncertain_window_reports_countdown_and_releases_after_expiry(tmp_path, monkeypatch):
    """取消分配进入保护期时报错需含剩余秒数倒计时，期满且无实例后立即允许释放重置。"""
    monkeypatch.setenv("BETTERCOLAB_UNCERTAIN_GRACE", "0.15")

    async def run():
        started, drop = asyncio.Event(), asyncio.Event()

        async def handle(req):
            path = req.url.path
            if path.endswith("/ccu-info"):
                return response(200, CCU)
            if path.endswith("/assignments"):
                return response(200, {"assignments": []})
            if path == "/tun/m/assign":
                if req.method == "POST":
                    started.set()
                    await drop.wait()
                    raise httpx.ReadTimeout("upstream dropped reply", request=req)
                return response(200, {"nbh": req.url.params["nbh"], "token": SECRET})
            raise AssertionError(f"unexpected request {req.method} {path}")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            task = asyncio.create_task(p.connect("L4", False))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            drop.set()
            with pytest.raises((ProviderError, asyncio.CancelledError)):
                await task
            with pytest.raises(ProviderError) as exc:
                await p.disconnect()
            assert "秒后重试断开" in str(exc.value)
            await asyncio.sleep(0.2)
            await p.disconnect()
            assert p._pending_request is None and p._owned_endpoint is None

    asyncio.run(run())


def test_verify_rejects_when_runtime_not_connected(tmp_path):
    """Colab 实例未连接或正在连接时调用 verify 应直接阻断，避免向未就绪内核重复报错。"""
    from fastapi.testclient import TestClient
    from bettercolab_backend.main import create_app

    app = create_app(state_dir=tmp_path)
    run_calls = []

    async def fail_if_called(*args, **kwargs):
        run_calls.append((args, kwargs))
        raise AssertionError("provider.run should not be called while disconnected")

    app.state.runtime.provider.run = fail_if_called
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        resp = client.post("/api/v1/models/wan-2.1/verify", json={"variantId": "1.3b-bf16"})
        assert resp.status_code == 409
        assert "请先等待 Colab 实例完成连接" in resp.json()["detail"]
        assert not run_calls

@pytest.mark.parametrize("outcome", ["empty", "late", "foreign", "busy", "bad-count", "unknown", "mismatch"])
def test_slow_503_rechecks_original_and_retries_only_if_empty(tmp_path, monkeypatch, outcome):
    monkeypatch.setattr("bettercolab_backend.provider._ASSIGN_BACKOFF", (0, 0, 0))
    from bettercolab_backend.provider import AllocationEmpty
    monkeypatch.setattr("bettercolab_backend.provider._SLOW_ASSIGN_SECONDS", 0)
    monkeypatch.setenv("BETTERCOLAB_UNCERTAIN_GRACE", "0.01")
    calls = []
    def handle(req):
        path = req.url.path
        if path.endswith("/ccu-info"):
            assert req.method == "GET"
            if outcome == "unknown":
                return httpx.Response(503)
            return response(200, dict(CCU, consumptionRateHourly=2 if outcome == "busy" else 0,
                                      assignmentsCount="?" if outcome == "bad-count" else 0))
        if path.endswith("/assignments"):
            assert req.method == "GET"
            return response(200, {"assignments": [{"endpoint": "someone-else"}] if outcome == "foreign" else []})
        assert path == "/tun/m/assign" and req.url.params["accelerator"] == "L4"
        calls.append((req.method, req.url.params["nbh"]))
        if req.method == "POST":
            return httpx.Response(503)
        if len(calls) == 4 and outcome in ("late", "mismatch"):
            return response(200, dict(ENDPOINT, nbh=calls[0][1] if outcome == "late" else "another"))
        return response(200, {"token": SECRET})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            if outcome == "late":
                assert (await p._allocate("L4", False)).endpoint == p._owned_endpoint == "our-endpoint"
            else:
                with pytest.raises(ProviderError) as err:
                    await p._allocate("L4", False)
                assert isinstance(err.value, AllocationEmpty) == (outcome == "empty")
                assert (p._pending_request is None) == (outcome == "empty")
                assert p._owned_endpoint is None and SECRET not in str(err.value)
            assert sum(m == "POST" for m, _ in calls) == (4 if outcome == "empty" else 1)
            assert len({n for _, n in calls}) == 1
    asyncio.run(run())


def test_slow_503_reconnect_without_reset_after_cloud_check(tmp_path, monkeypatch):
    monkeypatch.setattr("bettercolab_backend.provider._ASSIGN_BACKOFF", (0, 0, 0))
    from bettercolab_backend.config import ConfigStore
    from bettercolab_backend.colab_runtime import RuntimeManager
    from bettercolab_backend.ws_hub import EventHub
    from bettercolab_backend.provider import AllocationEmpty
    monkeypatch.setattr("bettercolab_backend.provider._SLOW_ASSIGN_SECONDS", 0)
    monkeypatch.setattr("bettercolab_backend.provider.runtime_tools.executable", lambda x: x)
    monkeypatch.setenv("BETTERCOLAB_UNCERTAIN_GRACE", "0.01")
    posts = []
    def handle(req):
        if req.method == "POST":
            assert req.url.path == "/tun/m/assign"
            posts.append(req.url.params["nbh"])
            return httpx.Response(503)
        if req.url.path.endswith("/ccu-info"):
            return response(200, CCU)
        if req.url.path.endswith("/assignments"):
            return response(200, {"assignments": []})
        return response(200, {"token": SECRET})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            manager = RuntimeManager(p, ConfigStore(tmp_path), EventHub())
            async with manager.hub.subscribe() as events:
                for _ in range(2):
                    with pytest.raises(AllocationEmpty):
                        await manager.connect("L4")
                    assert manager._snapshot()["state"] == "disconnected"
                    assert p._pending_request is None
                updates = [events.get_nowait() for _ in range(events.qsize())]
                assert any(e["type"] == "telemetry.tick" and e["payload"]["state"] == "disconnected"
                           for e in updates)
            assert len(set(posts)) == 2 and posts == [posts[0]] * 4 + [posts[4]] * 4
    asyncio.run(run())


def test_cancel_slow_503_keeps_original_for_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr("bettercolab_backend.provider._SLOW_ASSIGN_SECONDS", 0)
    async def run():
        poll = asyncio.Event()
        async def progress(message):
            if "迟到" in message:
                poll.set()
                await asyncio.Event().wait()
        seen = []
        def handle(req):
            seen.append((req.method, req.url.params["nbh"]))
            return httpx.Response(503) if req.method == "POST" else response(200, {"token": SECRET})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = ColabProvider(Auth(), tmp_path, client=client)
            p.set_observers(progress=progress)
            task = asyncio.create_task(p._allocate("L4", False))
            await asyncio.wait_for(poll.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(ProviderError, match="尚未确认"):
                await p.disconnect()
            assert p._pending_request["nbh"] == seen[0][1]
            assert [m for m, _ in seen] == ["GET", "POST", "GET", "GET"]
    asyncio.run(run())
