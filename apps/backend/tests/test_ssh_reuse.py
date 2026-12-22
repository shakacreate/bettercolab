"""Exercise the mount → engine handoff without allocating a remote runtime."""
import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from bettercolab_backend import ssh_transport
from bettercolab_backend.auth import ProviderError
from bettercolab_backend.config import ConfigStore
from bettercolab_backend.inference_engine import ComfyUIAdapter, InferenceEngine, _forward_with_backoff
from test_engine_transport import FixtureRuntime, _graph
from test_ssh_transport import PUBLIC, RT, check_private, empty_remote, inject_scanner, subject, ws_fixture


def fake_connection(code=None, **trace):
    return SimpleNamespace(returncode=code), SimpleNamespace(trace=ssh_transport.Trace(**trace))


@pytest.mark.parametrize("case", ["success", "wrong_echo", "busy"])
def test_handoff_on_loopback(tmp_path, case):
    async def run():
        ports = []

        async def remote(program, **kwargs):
            assert "('127.0.0.1', 8188)" in program
            if case == "busy":
                return "BC_PORT_BUSY"
            # Execute the real kernel snippet, using an ephemeral test port.
            program = program.replace("('127.0.0.1', 8188)", "('127.0.0.1', 0)").replace(
                "listener.listen(3)", "listener.listen(3); ports.append(listener.getsockname()[1])")
            output = []
            exec(program, {"ports": ports, "print": lambda msg, **kw: output.append(msg)})
            return "\n".join(output)

        async def tunnel(reader, writer):
            try:
                if await reader.read(4) == b"ping":
                    r, w = await asyncio.open_connection("127.0.0.1", ports[-1])
                    w.write(b"ping")
                    await w.drain()
                    reply = await r.read()
                    w.close()
                    await w.wait_closed()
                    writer.write(reply if case == "success" else b"x" * len(reply))
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with subject(tmp_path) as (p, logs), await asyncio.start_server(tunnel, "127.0.0.1", 0) as srv:
            local = srv.sockets[0].getsockname()[1]
            p._runtime = RT
            p._local_port = lambda: local
            p._ssh = AsyncMock(return_value=fake_connection(ws="open", http=101))
            p._execute = remote
            p._stop_ssh = AsyncMock()
            if case == "success":
                await p._probe_forward()
                assert p.forward_alive(8188)
                assert await asyncio.gather(p.forward(8188), p.forward(8188)) == [local, local]
                p._stop_ssh.assert_not_awaited()
                with socket.socket() as engine:
                    engine.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    engine.bind(("127.0.0.1", ports[0]))
                    engine.listen()
                p._generation += 1
                assert not p.forward_alive(8188)
                await p.reset_forward()
            else:
                with pytest.raises(ProviderError, match="真实性探测" if case == "wrong_echo" else "PORT"):
                    await p._probe_forward()
                assert not p.forward_alive(8188)
            p._ssh.assert_awaited_once()
            assert p._ssh.await_args.args[1][-1] == f"127.0.0.1:{local}:127.0.0.1:8188"
            p._stop_ssh.assert_awaited_once()
            check_private(*logs)
    asyncio.run(run())


@pytest.mark.parametrize("header,wait", [("75", 75), ("invalid", 60), ("999999", 86400)])
def test_pin_refused_observes_retry_after(tmp_path, monkeypatch, header, wait):
    def reject(conn, request):
        response = conn.respond(429, RT.proxy_token)
        response.headers["Retry-After"] = header
        return response

    async def run():
        async with subject(tmp_path) as (p, logs), ws_fixture(monkeypatch, empty_remote, reject=reject) as calls:
            inject_scanner(monkeypatch, "empty")
            p._runtime = RT
            with pytest.raises(ssh_transport.ForwardRateLimited) as exc:
                await p._known_hosts(RT, PUBLIC)
            assert exc.value.seconds == wait
            check_private(str(exc.value), *logs)
            with pytest.raises(ssh_transport.ForwardRateLimited):
                await p.forward(8188)
            assert len(calls) == 1 and p._known_identity is None and not p._relay_tasks
    asyncio.run(run())


def test_429_blocks_repeat_forward(tmp_path):
    async def run():
        async with subject(tmp_path) as (p, logs):
            p._runtime = RT
            p._ssh = AsyncMock(return_value=fake_connection(255, ws="rejected", http=429, retry_after=73))
            p._stop_ssh = AsyncMock()
            for _ in range(3):
                with pytest.raises(ssh_transport.ForwardRateLimited, match="429") as exc:
                    await p._probe_forward()
                assert 0 < exc.value.seconds <= 73
            p._ssh.assert_awaited_once()
            p._stop_ssh.assert_awaited_once()
            assert not p.forward_alive(8188)
    asyncio.run(run())


def test_engine_never_launched_when_forward_is_limited(tmp_path, models):
    model = models[0][0]
    _graph(tmp_path, model)
    rt = FixtureRuntime()
    rt.forward = AsyncMock(side_effect=ssh_transport.ForwardRateLimited(60))
    engine = InferenceEngine(rt, ConfigStore(tmp_path), transport=httpx.MockTransport(rt.http))
    with pytest.raises(ssh_transport.ForwardRateLimited):
        asyncio.run(engine.load_model(model, model["variants"][0]))
    assert not rt.calls and engine.current is None
    rt.forward.assert_awaited_once()


def test_cooldown_precedes_verify_install_and_unload(tmp_path, models, monkeypatch):
    from bettercolab_backend.recipe_manager import RecipeManager
    from bettercolab_backend.service import BetterColabService

    async def run():
        async with subject(tmp_path) as (p, logs):
            model = models[0][0]
            target = model["id"], model["variants"][0]["id"]
            engine = SimpleNamespace(current=("old", "fp16"), unload_current=AsyncMock())
            deployer = SimpleNamespace(verify=AsyncMock(), install=AsyncMock())
            runtime = SimpleNamespace(provider=p, connect=AsyncMock())
            service = BetterColabService(runtime, ConfigStore(tmp_path), RecipeManager(manifests=[model]),
                                         SimpleNamespace(), deployer=deployer, engine=engine)
            now = 496_906_000_000
            monkeypatch.setattr("time.monotonic_ns", lambda: now)
            with pytest.raises(ssh_transport.ForwardRateLimited) as exc:
                p._record_limit(ssh_transport.Trace(http=429, retry_after=73))
            assert exc.value.seconds == 73
            for action in (service.start, service.switch):
                with pytest.raises(ssh_transport.ForwardRateLimited):
                    await action(*target)
            runtime.connect.assert_not_awaited()
            deployer.verify.assert_not_awaited()
            deployer.install.assert_not_awaited()
            engine.unload_current.assert_not_awaited()
            now += 72_999_999_999
            with pytest.raises(ssh_transport.ForwardRateLimited) as exc:
                p.check_forward_limit()
            assert exc.value.seconds == 1
            now += 1
            p.check_forward_limit()
    asyncio.run(run())


@pytest.mark.parametrize("changed", [True, False])
def test_resume_read_only_on_same_instance(monkeypatch, changed):
    rt = FixtureRuntime()
    rt._generation = 1
    rt.forward = AsyncMock(side_effect=[ssh_transport.ForwardRateLimited(64), 29123])

    async def wait(seconds):
        assert seconds == 64
        if changed:
            rt._generation += 1

    monkeypatch.setattr(asyncio, "sleep", wait)
    if changed:
        with pytest.raises(RuntimeError, match="已断开"):
            asyncio.run(_forward_with_backoff(rt, resume_read=True))
        rt.forward.assert_awaited_once()
    else:
        assert asyncio.run(_forward_with_backoff(rt, resume_read=True)) == 29123
        assert rt.forward.await_count == 2


def test_slow_http_start_does_not_reset_live_tunnel(tmp_path, models, monkeypatch):
    model = models[0][0]
    _graph(tmp_path, model)
    rt = FixtureRuntime()
    rt.reset_forward = AsyncMock()
    rt.forward_alive = lambda port: True
    original = rt.run

    async def run(code, **kwargs):
        if "BC_ALIVE" in code:
            return "BC_ALIVE 1"
        return await original(code, **kwargs)

    attempts = 0

    def http(req):
        nonlocal attempts
        attempts += 1
        if attempts <= 16:
            raise httpx.ConnectError("warming up")
        return rt.http(req)

    rt.run = run
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    adapter = ComfyUIAdapter(rt, ConfigStore(tmp_path), transport=httpx.MockTransport(http))
    adapter._allow_test_reconnect = True

    async def check():
        try:
            assert await adapter.load_model(model, model["variants"][0]) == 29001
            assert rt.calls.count("forward") == rt.calls.count("launch") == 1
            rt.reset_forward.assert_not_awaited()
        finally:
            await adapter.aclose()
    asyncio.run(check())
