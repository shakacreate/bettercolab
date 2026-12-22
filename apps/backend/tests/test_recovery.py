"""重启后只读取回，拒绝跨账号、跨主机及跨任务操作。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from bettercolab_backend.gallery_manager import GalleryManager
from bettercolab_backend.inference_engine import JobManager, ComfyUIAdapter
from bettercolab_backend.models import GenerationJob
from bettercolab_backend.recovery import remember, recover, Observer
from bettercolab_backend.ws_hub import EventHub


@pytest.mark.parametrize("case", ["ok", "account", "pin", "endpoint", "multiple", "ticket", "empty"])
def test_recover_only_original_job(tmp_path, monkeypatch, case):
    async def run():
        folder = tmp_path / "ssh"
        folder.mkdir()
        host = folder / "bettercolab-original-0123456789abcdef.known_hosts"
        host.write_text("bettercolab-original ssh-ed25519 fixture")
        (folder / "identity_ed25519").touch()
        auth = SimpleNamespace(_tokens={"subject": "original-user", "bound": True})
        provider = SimpleNamespace(state_dir=tmp_path, auth=auth, _owned_endpoint="original",
                                   _known_identity=("bettercolab-original", host),
                                   _current=lambda: SimpleNamespace(endpoint="original"))
        cfg = SimpleNamespace(get=lambda: SimpleNamespace(networkProxyUrl=""))
        engine = SimpleNamespace(_adapter=ComfyUIAdapter(SimpleNamespace(provider=provider), cfg))
        job = GenerationJob(id=uuid4().hex, modelId="model", variantId="v", taskId="t2i",
                            outputType="image", params={"seed": 34}, createdAt="now", progress=1, status="running")
        path = remember(engine, job, "ticket")
        assert "original-user" not in path.read_text()
        if case == "account":
            auth._tokens["subject"] = "someone-else"
        if case == "pin":
            host.write_text("bettercolab-original ssh-ed25519 changed")
        row = {"endpoint": "other" if case == "endpoint" else "original",
               "runtimeProxyInfo": {"url": "https://test.prod.colab.dev/", "token": uuid4().hex}}
        rows = [row] * (2 if case == "multiple" else 0 if case == "empty" else 1)
        google = AsyncMock(return_value={"assignments": rows})
        forward = AsyncMock(return_value=2345)
        monkeypatch.setattr(Observer, "_google", google)
        monkeypatch.setattr(Observer, "forward", forward)
        release = AsyncMock()
        monkeypatch.setattr(Observer, "_release_endpoint", release)
        async def read(self, route):
            if route == "/queue":
                return {"queue_running": [[0, "another"]], "queue_pending": []}
            assert route == "/history/ticket"
            if case == "ticket":
                return {}
            return {"ticket": {"status": {"status_str": "success"},
                               "outputs": {"1": {"images": [{"type": "output", "filename": "result.png"}]}}}}

        async def download(self, artifact, target):
            assert artifact.filename == "result.png"
            target.write_bytes(b"result")

        monkeypatch.setattr(ComfyUIAdapter, "_get", read)
        monkeypatch.setattr(ComfyUIAdapter, "download", download)
        gallery = GalleryManager()
        jobs = JobManager(engine, gallery, EventHub())
        model = {"name": "测试", "recipeVersion": "1", "pinnedEnv": {"engine": "comfyui"}}
        service = SimpleNamespace(jobs=jobs, auth=auth, config=cfg, _gallery=gallery,
                                  recipes=SimpleNamespace(variant=lambda *args: (model, {})),
                                  gallery=lambda: gallery.list_items(tmp_path),
                                  _settings=lambda: {"localOutputDir": str(tmp_path)})
        await recover(service, path)
        release.assert_not_called()
        if case == "ok":
            assert not path.exists() and service.gallery()[0].id == job.id
            assert jobs.jobs[job.id].status == "completed"
        else:
            assert path.exists() and not service.gallery()
            if case != "ticket":
                forward.assert_not_called()
        for call in google.await_args_list:
            assert call.args == ("GET", "/tun/m/assignments")

    asyncio.run(run())
