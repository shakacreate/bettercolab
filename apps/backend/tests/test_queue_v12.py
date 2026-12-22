"""离线验证串行、排程控制、发布与实例释放。"""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from bettercolab_backend.deployer import build_install_script
from bettercolab_backend.gallery_manager import GalleryManager
from bettercolab_backend.inference_engine import JobManager, _forward_with_backoff
from bettercolab_backend.main import create_app
from bettercolab_backend.ws_hub import EventHub
from test_api_contract import validate_response
from test_jobs import EngineTransport


class Engine(EngineTransport):
    def __init__(self):
        super().__init__()
        self.runtime = SimpleNamespace(begin_activity=lambda: None, end_activity=lambda: None,
                                       disconnect=AsyncMock())
        self.running = False
        self.seen = []

    async def submit_job(self, task_id, params):
        assert not self.running
        self.seen.append(params["prompt"])
        if params["prompt"] == "失败":
            raise RuntimeError("模拟生成失败")
        self.running = True
        await asyncio.sleep(0)
        return await super().submit_job(task_id, params)

    async def download(self, artifact, target):
        await asyncio.sleep(0)
        await super().download(artifact, target)
        self.running = False


@pytest.fixture
def queued(models, tmp_path):
    model = models[0][0]
    engine = Engine()
    manager = JobManager(engine, GalleryManager(), EventHub())

    async def add(prompt, **options):
        return await manager.submit(model, model["variants"][0], "t2i", {"prompt": prompt},
                                    {"localOutputDir": str(tmp_path), "backupToDrive": True}, **options)

    return manager, engine, add


def test_queue_batch_and_release(queued, tmp_path):
    manager, engine, add = queued

    async def run():
        async def release():
            assert len(manager.gallery.list_items(tmp_path)) == 8
            assert [c[0] for c in engine.calls[-2:]] == ["backup", "download"]
            with pytest.raises(RuntimeError):
                await add("释放中禁止入队")
        engine.runtime.disconnect.side_effect = release
        first = await add("测试", count=8, autoDisconnect=True)
        await manager.drain()
        items = manager.gallery.list_items(tmp_path)
        assert len(items) == 8 and {i.batchId for i in items} == {first.batchId}
        assert len({i.params["seed"] for i in items}) == 8
        assert all(0 <= i.params["seed"] < 2**32 and i.driveBackedUp for i in items)
        engine.runtime.disconnect.assert_awaited_once()
        assert not manager.auto_disconnect and not manager.busy
        manager.gallery.change(tmp_path, [first.id], "favorite")
        kept = manager.gallery.change(tmp_path, [i.id for i in items], "archive")
        assert [i.id for i in kept] == [first.id] and kept[0].favorite
        assert len(list((tmp_path / "bettercolab_trash").glob("*/*.png"))) == 7
        assert not any(log["level"] == "ERROR" for log in manager.hub.logs())

    asyncio.run(run())


@pytest.mark.parametrize("pause", [False, True])
def test_queue_pause_move_cancel_and_error(queued, pause):
    manager, engine, add = queued

    async def run():
        await manager.change(paused=True, pauseOnError=pause)
        a, b, c = await add("末尾"), await add("取消"), await add("失败")
        await manager.drain()
        assert manager.busy and not engine.seen
        await manager.cancel(b.id)
        with pytest.raises(ValueError):
            await manager.change(pending=[b.id, c.id])
        await manager.change(pending=[c.id, a.id], paused=False)
        await manager.drain()
        if pause:
            assert engine.seen == ["失败"] and manager.paused
            await manager.change(paused=False)
            await manager.drain()
        assert engine.seen == ["失败", "末尾"]
        assert [j.status for j in manager.jobs.values()] == ["completed", "cancelled", "failed"]
        engine.runtime.disconnect.assert_not_called()

    asyncio.run(run())


def test_no_release_on_transfer_failure(queued):
    manager, engine, add = queued

    async def run():
        engine.download = AsyncMock(side_effect=OSError("磁盘已满"))
        await add("未回传", autoDisconnect=True)
        await manager.drain()
        engine.runtime.disconnect.assert_not_called()
        assert "回传未确认" in manager.hub.logs()[-1]["message"]

    asyncio.run(run())


def test_forward_backoff_and_security(monkeypatch):
    async def run():
        sleep = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", sleep)
        forward = AsyncMock(side_effect=[RuntimeError("ws=timeout"), RuntimeError("ws=timeout"), 3210])
        runtime = SimpleNamespace(provider=SimpleNamespace(forward=forward))
        assert await _forward_with_backoff(runtime) == 3210
        assert [c.args for c in sleep.await_args_list] == [(6,), (15,)]
        forward.side_effect = RuntimeError("主机密钥不符 ws=timeout")
        with pytest.raises(RuntimeError):
            await _forward_with_backoff(runtime)
        assert forward.await_count == 4
        forward.side_effect = RuntimeError("http=429")
        with pytest.raises(RuntimeError):
            await _forward_with_backoff(runtime)
        assert forward.await_count == 5
        assert sleep.await_count == 2

    asyncio.run(run())


def test_reuse_requires_pin_check_and_first_scan(models, tmp_path):
    from bettercolab_backend.config import ConfigStore
    from bettercolab_backend.recipe_manager import RecipeManager
    from bettercolab_backend.service import BetterColabService

    model = models[0][0]
    variant = model["variants"][0]
    script = build_install_script(model, variant)
    assert script.index("check --isolated") < script.index("BC_ENV_REUSED") < script.index("mktemp -d")
    assert script.index("ln -sT --") < script.index("echo \"$pin\"") < script.index("mv -Tf")
    assert "cache-dir=/tmp/" in script and "--progress-bar=off" in script
    assert "pin=" in script

    async def run():
        runtime = SimpleNamespace(status=AsyncMock(return_value={"state": "connected"}),
                                  begin_activity=lambda: None, end_activity=lambda: None,
                                  set_active=lambda *args: None)
        deployer = SimpleNamespace(verify=AsyncMock(return_value={"modelId": model["id"],
                                   "variantId": variant["id"], "passed": True}), install=AsyncMock(return_value=True))
        engine = SimpleNamespace(current=None, port=42, load_model=AsyncMock())
        hub = SimpleNamespace(publish=AsyncMock(), log=AsyncMock())
        service = BetterColabService(runtime, ConfigStore(tmp_path), RecipeManager(manifests=[model]),
                                     hub, deployer=deployer, engine=engine)
        await service.start(model["id"], variant["id"])
        await service.drain()
        assert deployer.verify.await_count == 1 and engine.load_model.await_count == 1
        assert service.status()["overallStatus"] == "ready"

    asyncio.run(run())


def test_queue_wire(tmp_path):
    with TestClient(create_app(state_dir=tmp_path), base_url="http://localhost:8765") as client:
        url = "/api/v1/queue"
        result = validate_response(client.patch(url, json={"paused": True}), url, "patch", 200)
        assert result.json()["paused"] and not result.json()["autoDisconnect"]
        url = "/api/v1/jobs"
        validate_response(client.get(url), url, "get", 200)
        assert client.patch("/api/v1/queue", json={"pending": ["missing"]}).status_code == 400


def test_unknown_remote_blocks_release_across_batches(queued):
    manager, engine, add = queued

    async def run():
        wait = engine.wait_result
        engine.wait_result = AsyncMock(side_effect=TimeoutError())
        await add("丢失回执", count=2, autoDisconnect=True)
        await manager.drain()
        assert manager.paused and len(manager.snapshot()["pending"]) == 1
        engine.runtime.disconnect.assert_not_called()
        engine.running = False
        engine.wait_result = wait
        await manager.change(paused=False)
        await manager.drain()
        await add("下一批", autoDisconnect=True)
        await manager.drain()
        engine.runtime.disconnect.assert_not_called()
        manager.reset_session()
        await add("新会话", autoDisconnect=True)
        await manager.drain()
        engine.runtime.disconnect.assert_awaited_once()

    asyncio.run(run())


def test_no_release_without_saved_output(queued):
    manager, engine, add = queued

    async def run():
        await add("失败", autoDisconnect=True)
        await manager.drain()
        engine.runtime.disconnect.assert_not_called()

    asyncio.run(run())


def test_protected_output_directory_fails_once(queued, monkeypatch):
    manager, engine, add = queued
    original = Path.mkdir
    attempts = []

    def denied(path, *args, **kwargs):
        if path.name.startswith(".bc-export-"):
            attempts.append(path)
            raise PermissionError
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", denied)

    async def run():
        job = await add("权限不足", autoDisconnect=True)
        await manager.drain()
        assert len(attempts) == 1
        assert "文件夹权限" in manager.jobs[job.id].errorMessage
        engine.runtime.disconnect.assert_not_called()

    asyncio.run(run())
