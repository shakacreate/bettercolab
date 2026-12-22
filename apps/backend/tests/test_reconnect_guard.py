"""重连、计费与主机公钥目录的离线回归。"""
import asyncio
import time
from pathlib import Path
import httpx
import pytest

from bettercolab_backend import provider, ssh_transport, recovery
from bettercolab_backend.auth import ProviderError
from bettercolab_backend.colab_runtime import RuntimeManager
from bettercolab_backend.config import ConfigStore
from bettercolab_backend.ws_hub import EventHub
from test_colab_allocation_protocol import Auth, CCU, ENDPOINT, response


def test_slow_first_then_success_same_request(tmp_path, monkeypatch):
    monkeypatch.setattr(provider, "_ASSIGN_BACKOFF", (0, 0, 0))
    monkeypatch.setattr(provider, "_SLOW_ASSIGN_SECONDS", 0)
    monkeypatch.setenv("BETTERCOLAB_UNCERTAIN_GRACE", "0.01")
    ids, checks = [], []
    def handle(req):
        if req.url.path.endswith("/ccu-info"):
            checks.append("cu")
            return response(200, CCU)
        if req.url.path.endswith("/assignments"):
            checks.append("list")
            return response(200, {"assignments": []})
        assert req.url.path == "/tun/m/assign" and req.url.params["accelerator"] == "L4"
        if req.method == "GET":
            return response(200, {"token": "fixture"})
        if ids:
            assert checks == ["cu", "list"]
        ids.append(req.url.params["nbh"])
        return httpx.Response(503) if len(ids) == 1 else response(200, ENDPOINT)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = provider.ColabProvider(Auth(), tmp_path, client=client)
            assert (await p._allocate("L4", False)).endpoint == ENDPOINT["endpoint"]
            assert len(ids) == 2 and ids[0] == ids[1]
    asyncio.run(run())


@pytest.mark.parametrize("busy", [True, False])
def test_release_delay_only_observes_account(tmp_path, monkeypatch, busy):
    reads = []
    async def no_wait(_):
        pass
    monkeypatch.setattr(provider.asyncio, "sleep", no_wait)
    def handle(req):
        assert req.method == "GET"
        if req.url.path.endswith("/ccu-info"):
            reads.append(1)
            return response(200, dict(CCU, consumptionRateHourly=2 if busy or len(reads)==1 else 0))
        assert req.url.path.endswith("/assignments")
        return response(200, {"assignments": [{"endpoint":"foreign"}] if len(reads)==1 else []})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = provider.ColabProvider(Auth(), tmp_path, client=client)
            p._release_at = time.monotonic()
            if busy:
                with pytest.raises(ProviderError, match="仍报告"):
                    await p._preflight("L4")
                assert len(reads) == 4
            else:
                await p._preflight("L4")
                assert len(reads) == 2
    asyncio.run(run())


@pytest.mark.parametrize("release_ok", [True, False])
def test_ssh_failure_clears_only_confirmed_release(tmp_path, monkeypatch, release_ok):
    monkeypatch.setattr(provider.runtime_tools, "executable", lambda n:n)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("未预期的网络请求"))) as client:
            p = provider.ColabProvider(Auth(), tmp_path, client=client)
            manager = RuntimeManager(p, ConfigStore(tmp_path), EventHub())
            grants, releases = [], []
            async def noop(*a):
                pass
            async def allocate(gpu, mem):
                grants.append(gpu)
                p._owned_endpoint = "owned"
                return provider.Runtime("owned", "https://test.prod.colab.dev", "fixture", "L4", "L4")
            async def stats():
                return {"gpuName":"L4","vramTotalGb":24}
            async def fail():
                raise ProviderError("SSH 主机记录无法写入。[pin=probe-unwritable]")
            async def release(ep):
                releases.append(ep)
                if not release_ok:
                    raise ProviderError("释放未确认")
            p._preflight, p._allocate, p._wait_first_stats = noop, allocate, stats
            p._mount, p._probe_forward, p._release_endpoint = noop, fail, release
            with pytest.raises(ProviderError, match="实例已释放" if release_ok else "未确认释放"):
                await manager.connect("L4")
            assert grants == ["L4"] and releases == ["owned"]
            assert manager._snapshot()["state"] == ("disconnected" if release_ok else "error")
            assert p._owned_endpoint == (None if release_ok else "owned")
            if not release_ok:
                with pytest.raises(ProviderError):
                    await manager.connect("T4")
                assert grants == ["L4"]
    asyncio.run(run())


def test_readonly_pin_folder_preserves_identity(tmp_path, monkeypatch):
    primary = tmp_path / "ssh"
    primary.mkdir()
    original = ssh_transport._verify_probe_writable
    def blocked(path):
        if path.parent == primary:
            raise PermissionError()
        original(path)
    monkeypatch.setattr(ssh_transport, "_verify_probe_writable", blocked)
    p = provider.ColabProvider(Auth(), tmp_path)
    with pytest.raises(ProviderError, match="尚未申请显卡"):
        p._check_pin_directory()
    for f in ("identity_ed25519", "identity_ed25519.pub"):
        (primary / f).touch()
    p._check_pin_directory()
    alt = p._pin_directory()
    assert alt != primary and alt.is_dir() and not list(alt.iterdir())
    asyncio.run(p.disconnect())
    assert not alt.exists() and (primary / "identity_ed25519").exists()


def test_mixed_case_receipt_matches_only_expected_host(tmp_path):
    (tmp_path / "ssh").mkdir()
    alias = "bettercolab-example"
    name = alias+"-0123456789abcdef.known_hosts"
    (tmp_path / "ssh" / name).write_text(alias+" ssh-ed25519 fixture", encoding="ascii")
    assert recovery._host(tmp_path, "Example", name)[0][0] == alias
    with pytest.raises(ValueError):
        recovery._host(tmp_path, "another", name)


def test_pin_diagnostics_keep_no_raw_values(tmp_path):
    from bettercolab_backend.diagnostics import History
    h = History(tmp_path)
    h.record("2026-12-20T17:16:47.000Z", "google", "private.example pin=probe-unwritable")
    assert History(tmp_path).rows[0][1:] == ("instance", "PIN_DIR")
    assert "private" not in h.path.read_text()


def test_real_ssh_uses_alternate_pin_directory(tmp_path, monkeypatch):
    from test_ssh_transport import (
        _make_real_ed25519_host_key, _make_real_ssh_ws_handler, ws_fixture,
        subject, PUBLIC, RT, _find_bundled_ssh_for_test,
    )
    ssh = _find_bundled_ssh_for_test()
    if not ssh:
        import shutil
        ssh = shutil.which("ssh")
    if not ssh:
        pytest.skip("OpenSSH client not installed")
    monkeypatch.setattr(provider.runtime_tools, "required", lambda name: str(ssh))
    host_priv, host_blob, expected_b64 = _make_real_ed25519_host_key()
    primary = tmp_path / "ssh"
    original = ssh_transport._verify_probe_writable

    def blocked(path):
        if path.parent == primary:
            raise PermissionError()
        original(path)

    monkeypatch.setattr(ssh_transport, "_verify_probe_writable", blocked)

    async def run():
        async with subject(tmp_path) as (p, logs), ws_fixture(
            monkeypatch, _make_real_ssh_ws_handler(host_priv, host_blob, prepend_ignore=True)
        ):
            p.auth = Auth()
            for f in ("identity_ed25519", "identity_ed25519.pub"):
                (primary / f).touch()
            p._check_pin_directory()
            alias, path = await p._known_hosts(RT, PUBLIC)
            assert path.parent != primary
            assert path.read_text("ascii").split() == [alias, "ssh-ed25519", expected_b64]
            await p.disconnect()
            assert not path.exists()
    asyncio.run(run())


def test_denied_history_does_not_stall_http_or_lose_live_error(tmp_path, monkeypatch):
    import os
    import tempfile
    from fastapi.testclient import TestClient
    from bettercolab_backend.main import create_app
    from bettercolab_backend.models import AppConfigPatch

    hub = EventHub()
    hub.restore_failures(tmp_path)
    cfg = ConfigStore(tmp_path)
    calls = []
    orig = os.open

    def denied(path, flags, *args, **kw):
        if Path(path).parent == tmp_path and flags & os.O_CREAT:
            calls.append(path)
            raise PermissionError(13, "denied")
        return orig(path, flags, *args, **kw)

    class FailedRuntime:
        async def connect(self, *args, **kwargs):
            raise provider.AllocationEmpty("这次没拿到 L4（连续两次 HTTP 503）。云端 0 个实例，0 CU/小时。")

    app = create_app(state_dir=tmp_path, runtime=FailedRuntime(), hub=hub)
    monkeypatch.setattr(tempfile, "TMP_MAX", 50)
    monkeypatch.setattr(os, "open", denied)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for _ in range(2):
            r = client.post("/api/v1/colab/connect", json={"gpuTier":"L4","highMem":False})
            assert r.status_code == 503 and "这次没拿到" in r.json()["detail"]
            assert client.get("/api/v1/health").status_code == 200
            assert "这次没拿到" in client.get("/api/v1/logs").json()["entries"][-1]["message"]
    assert len(calls) == 2 and hub.history.rows[-1][-1] == "NOT_ALLOCATED"
    before = cfg.get()
    with pytest.raises(PermissionError):
        cfg.patch(AppConfigPatch(idleTimeoutMinutes=10))
    assert len(calls) == 3 and cfg.get() == before


def test_slow_disk_does_not_block_ws_and_clear_does_not_restore_old_rows(tmp_path, monkeypatch):
    import threading
    hub = EventHub()
    hub.restore_failures(tmp_path)
    ready, done = threading.Event(), threading.Event()
    save = hub.history.save

    def delayed(rows):
        ready.set()
        done.wait(2)
        save(rows)

    monkeypatch.setattr(hub.history, "save", delayed)

    async def run():
        async with hub.subscribe() as stream:
            task = asyncio.create_task(hub.log("ERROR", "google", "SSH pin=timeout"))
            try:
                assert (await asyncio.wait_for(stream.get(), 1))["type"] == "log.entry"
                assert await asyncio.to_thread(ready.wait, 1)
                await asyncio.wait_for(task, 1)
                hub.clear_log_cache()
            finally:
                done.set()
    asyncio.run(run())
    assert not hub.history.path.exists() and not hub.history.rows


@pytest.mark.parametrize("outcome", ["success", "late", "charged", "count_missing", "cancel", "foreign"])
def test_two_slow_503_same_l4_reconciled_before_third(tmp_path, monkeypatch, outcome):
    monkeypatch.setattr(provider, "_SLOW_ASSIGN_SECONDS", 0)
    monkeypatch.setattr(provider, "_ASSIGN_BACKOFF", (0, 0, 0))
    monkeypatch.setenv("BETTERCOLAB_UNCERTAIN_GRACE", "0.01")
    posts, lookups, ids = [], [], set()

    def handle(req):
        if req.url.path.endswith("/ccu-info"):
            data = dict(CCU)
            if len(posts) == 2:
                if outcome == "charged":
                    data["consumptionRateHourly"] = 2.73
                if outcome == "count_missing":
                    del data["assignmentsCount"]
            return response(200, data)
        if req.url.path.endswith("/assignments"):
            lookups.append(len(posts))
            busy = outcome == "foreign" and len(posts) == 2
            return response(200, {"assignments": [{"endpoint": "foreign"}] if busy else []})
        assert req.url.path == "/tun/m/assign" and req.url.params["accelerator"] == "L4"
        ids.add(req.url.params["nbh"])
        if req.method == "GET":
            if outcome == "late" and len(posts) == 2:
                return response(200, ENDPOINT)
            return response(200, {"token": f"test-{len(posts)}"})
        assert req.method == "POST"
        assert req.headers["X-Goog-Colab-Token"] == f"test-{len(posts)}"
        posts.append(len(posts))
        return httpx.Response(503) if len(posts) <= 2 else response(200, ENDPOINT)

    async def run():
        async def log(s):
            if outcome == "cancel" and "迟到" in s and len(posts) == 2:
                raise asyncio.CancelledError()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = provider.ColabProvider(Auth(), tmp_path, client=client)
            p.set_observers(progress=log)
            if outcome in ("success", "late"):
                assert (await p._allocate("L4", False)).endpoint == ENDPOINT["endpoint"]
                if outcome == "success":
                    assert lookups == [1, 2]
            else:
                with pytest.raises(asyncio.CancelledError if outcome == "cancel" else ProviderError):
                    await p._allocate("L4", False)
                assert p._pending_request and p._owned_endpoint is None
            assert len(posts) == (3 if outcome == "success" else 2)
            assert len(ids) == 1
    asyncio.run(run())


def test_get_503_retry_cannot_post_if_original_is_ready(tmp_path, monkeypatch):
    calls = []
    async def sleep(_):
        pass
    monkeypatch.setattr(provider.asyncio, "sleep", sleep)

    def handle(req):
        assert req.method == "GET"
        calls.append(req.url.params["nbh"])
        return httpx.Response(503) if len(calls) == 1 else response(200, ENDPOINT)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            p = provider.ColabProvider(Auth(), tmp_path, client=client)
            assert (await p._allocate("L4", False)).endpoint == ENDPOINT["endpoint"]
            assert len(calls) == 2 and calls[0] == calls[1]
    asyncio.run(run())
