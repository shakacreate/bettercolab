"""Loopback HTTP + kernel protocol contract tests; no live Google assignment."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest

from bettercolab_backend.config import ConfigStore
from bettercolab_backend.deployer import engine_root
from bettercolab_backend.gallery_manager import GalleryManager
from bettercolab_backend.inference_engine import InferenceEngine, JobManager
from bettercolab_backend.native_worker import SOURCE
from bettercolab_backend.workflows import compile_graph, load_graphs
from bettercolab_backend.ws_hub import EventHub


class FixtureRuntime:
    def __init__(self, fail_release=False, model_id="model-a"):
        self.provider = self
        self.calls = []
        self.activity = 0
        self.fail_release = fail_release
        self.model_id = model_id

    def begin_activity(self):
        self.activity += 1

    def end_activity(self):
        self.activity -= 1

    async def status(self):
        return {"gpuTier": "L4", "vramTotalGb": 24.0}

    async def run(self, code, **kwargs):
        compile(code, "<remote-worker>", "exec")
        if "BC_START" in code:
            assert "127.0.0.1" in code and "start_new_session=True" in code
            assert f"/content/BetterColab/{self.model_id}/fp16/" in code
            self.calls.append("launch")
            return "BC_START 1234 100"
        if "BC_BACKUP" in code:
            assert f"/content/drive/MyDrive/BetterColab/outputs/{self.model_id}/" in code
            assert self.activity == 1
            self.calls.append("backup")
            return "BC_BACKUP 7"
        if "BC_STOP" in code:
            self.calls.append("stop")
            return "BC_STOP 900" if self.fail_release else "BC_STOP 102"
        raise AssertionError("unexpected kernel command")

    async def forward(self, remote):
        assert remote == 8188
        self.calls.append("forward")
        return 29001

    def http(self, req):
        url = req.url
        assert url.host == "127.0.0.1" and url.port == 29001
        self.calls.append(url.path)
        if url.path == "/system_stats":
            result = {"devices": [{"type": "cuda", "vram_total": 24000000000}]}
        elif url.path == "/object_info":
            result = {"FixtureOutput": {}}
        elif url.path == "/prompt":
            args = json.loads(req.content)["prompt"]["1"]["inputs"]
            assert args == {"text": "hello", "model": "good.bin", "seed": 42}
            result = {"prompt_id": "abcd"}
        elif url.path == "/history/abcd":
            result = {"abcd": {"status": {"completed": True},
                               "outputs": {"1": {"images": [
                                   {"filename": "temp.png", "type": "temp"},
                                   {"filename": "image.png", "type": "output", "subfolder": "dir"},
                               ]}}}}
        elif url.path == "/view":
            assert dict(url.params) == {"filename": "image.png", "subfolder": "dir", "type": "output"}
            return httpx.Response(200, content=b"content", headers={"content-type": "image/png"})
        elif url.path == "/free":
            assert json.loads(req.content) == {"free_memory": True, "unload_models": True}
            result = {}
        else:
            raise AssertionError("unexpected HTTP request")
        return httpx.Response(200, json=result)


def _graph(tmp_path, model):
    folder = tmp_path / "workflows" / model["id"] / "fp16" / model["pinnedEnv"]["engineCommit"]
    folder.mkdir(parents=True)
    graph = {"1": {"class_type": "FixtureOutput",
                   "inputs": {"text": "$param.prompt", "model": "$file.good", "seed": "$param.seed"}}}
    (folder / "t2i.json").write_text(json.dumps(graph))


@pytest.mark.parametrize("model_id", ["model-a", "qwen-image-2.1", "wan-2.1"])
def test_engine_tunnel_to_gallery_and_unload(tmp_path, models, model_id):
    model = models[0][0]
    model["id"] = model_id
    variant = model["variants"][0]
    _graph(tmp_path, model)
    runtime = FixtureRuntime(model_id=model_id)
    engine = InferenceEngine(runtime, ConfigStore(tmp_path), transport=httpx.MockTransport(runtime.http))

    async def check():
        assert await engine.load_model(model, variant) == 29001
        jobs = JobManager(engine, GalleryManager(), EventHub())
        cfg = {"localOutputDir": str(tmp_path / "output"), "backupToDrive": True}
        job = await jobs.submit(model, variant, "t2i", {"prompt": "hello", "seed": 42}, cfg)
        await jobs.drain()
        actual = jobs.jobs[job.id]
        assert actual.status == "completed", actual
        assert actual.modelId == model_id
        assert Path(actual.localOutputPath).read_bytes() == b"content"
        assert f"_{model_id}_seed42_" in Path(actual.localOutputPath).name
        assert jobs.gallery.list_items(cfg["localOutputDir"])[0].modelId == model_id
        assert actual.driveBackupPath.endswith(Path(actual.localOutputPath).name)
        assert runtime.activity == 0
        await engine.unload_current()
        assert engine.current is None
        assert runtime.calls == ["forward", "launch", "/system_stats", "/object_info",
                                 "/prompt", "/history/abcd", "backup", "/view", "/free", "stop"]

    asyncio.run(check())


@pytest.mark.parametrize(("model_id", "task_id", "expected_node"), [
    ("wan-2.1", "t2v", "SaveVideo"),
    ("wan-2-1", "t2v", "SaveVideo"),
    ("qwen-image-2.1", "t2i", "SaveImage"),
    ("qwen-image-2-1", "t2i", "SaveImage"),
])
def test_builtin_graphs_resolve_dotted_ids_and_legacy_aliases(
    tmp_path, models, model_id, task_id, expected_node,
):
    model = models[0][0]
    model["id"] = model_id
    variant = model["variants"][0]
    variant["files"] = [
        {"id": role, "role": role, "filename": f"{role}.safetensors"}
        for role in ("diffusion_model", "text_encoder", "vae")
    ]
    model["tasks"][0]["id"] = task_id
    graph = load_graphs(tmp_path, model, variant)[task_id]
    compiled = compile_graph(graph, variant, {
        "aspect": "832x480", "cfg": 4.0, "steps": 18, "seed": 42, "prompt": "test",
    })
    assert engine_root(model, variant) == f"/content/BetterColab/{model_id}/fp16"
    assert model["id"] == model_id
    assert expected_node in {node["class_type"] for node in compiled.values()}
    assert compiled["1"]["inputs"]["unet_name"] == "diffusion_model.safetensors"


@pytest.mark.parametrize("model_id", ["../wan-2.1", ".", "qwen-image-2.1.", "wan-2+1"])
def test_model_ids_are_not_arbitrary_workflow_paths(tmp_path, models, model_id):
    model = models[0][0]
    model["id"] = model_id
    variant = model["variants"][0]
    with pytest.raises(ValueError):
        load_graphs(tmp_path, model, variant)
    with pytest.raises(ValueError):
        engine_root(model, variant)


def test_release_rejects_unconfirmed_vram_recovery(tmp_path, models):
    model = models[0][0]
    _graph(tmp_path, model)
    runtime = FixtureRuntime(fail_release=True)
    engine = InferenceEngine(runtime, ConfigStore(tmp_path), transport=httpx.MockTransport(runtime.http))

    async def check():
        await engine.load_model(model, model["variants"][0])
        with pytest.raises(RuntimeError, match="显存"):
            await engine.unload_current()
        with pytest.raises(RuntimeError, match="尚未释放"):
            await engine.load_model(model, model["variants"][0])
        await engine.aclose()

    asyncio.run(check())


def test_incompatible_graph_refuses_to_report_ready(tmp_path, models):
    model = models[0][0]
    runtime = FixtureRuntime()
    engine = InferenceEngine(runtime, ConfigStore(tmp_path), transport=httpx.MockTransport(runtime.http))

    async def check():
        with pytest.raises(RuntimeError, match="推理图"):
            await engine.load_model(model, model["variants"][0])
        assert engine.current is None and not runtime.calls

    asyncio.run(check())
    compile(SOURCE, "<native-worker>", "exec")


def test_cancellation_is_remote_and_stops_before_local_publish(tmp_path, models):
    model = models[0][0]
    _graph(tmp_path, model)
    runtime = FixtureRuntime()

    async def check():
        polled = asyncio.Event()

        async def waiting(req):
            if req.url.path == "/history/abcd":
                polled.set()
                await asyncio.sleep(60)
            if req.url.path in {"/queue", "/interrupt"}:
                data = json.loads(req.content)
                assert data in ({"delete": ["abcd"]}, {"prompt_id": "abcd"})
                runtime.calls.append(req.url.path)
                return httpx.Response(200, json={})
            return runtime.http(req)

        engine = InferenceEngine(runtime, ConfigStore(tmp_path), transport=httpx.MockTransport(waiting))
        await engine.load_model(model, model["variants"][0])
        jobs = JobManager(engine, GalleryManager(), EventHub())
        cfg = {"localOutputDir": str(tmp_path / "output"), "backupToDrive": False}
        job = await jobs.submit(model, model["variants"][0], "t2i", {"prompt": "hello", "seed": 42}, cfg)
        await asyncio.wait_for(polled.wait(), timeout=2)
        await asyncio.wait_for(jobs.cancel(job.id), timeout=2)
        assert jobs.jobs[job.id].status == "cancelled"
        assert runtime.calls[-2:] == ["/queue", "/interrupt"]
        assert not Path(cfg["localOutputDir"]).exists()
        assert not jobs.busy and runtime.activity == 0
        await engine.aclose()

    asyncio.run(check())


def test_partial_download_does_not_leave_published_files(tmp_path, models):
    model = models[0][0]
    _graph(tmp_path, model)
    runtime = FixtureRuntime()

    def truncated(req):
        if req.url.path == "/view":
            return httpx.Response(200, content=b"cut", headers={"content-length": "7"})
        return runtime.http(req)

    async def check():
        engine = InferenceEngine(runtime, ConfigStore(tmp_path), transport=httpx.MockTransport(truncated))
        await engine.load_model(model, model["variants"][0])
        jobs = JobManager(engine, GalleryManager(), EventHub())
        cfg = {"localOutputDir": str(tmp_path / "output"), "backupToDrive": True}
        job = await jobs.submit(model, model["variants"][0], "t2i", {"prompt": "hello", "seed": 42}, cfg)
        await jobs.drain()
        assert jobs.jobs[job.id].status == "unconfirmed"
        assert jobs.paused and "回传待重试" in jobs.jobs[job.id].stepLabel
        assert runtime.calls.count("backup") == 1  # Drive survives interrupted local transfer
        assert not any(f.is_file() for f in Path(cfg["localOutputDir"]).rglob("*"))
        await engine.aclose()

    asyncio.run(check())


def test_tunnel_reopens_on_transport_error_during_wait_and_download(tmp_path, models):
    """验证长时推理与下载回传期间 SSH 转发端口断开时可自动检测存活并重建隧道。"""
    model = models[0][0]
    _graph(tmp_path, model)
    runtime = FixtureRuntime()
    ports = [29001, 29002, 29003]
    runtime.active_updates = []
    runtime.reset_calls = 0

    def set_active(model_id, variant_id, port=None):
        runtime.active_updates.append((model_id, variant_id, port))

    runtime.set_active = set_active

    async def reset_forward():
        runtime.reset_calls += 1
        runtime.calls.append("reset_forward")

    runtime.reset_forward = reset_forward

    async def forward(remote):
        assert remote == 8188
        runtime.calls.append("forward")
        return ports[min(runtime.calls.count("forward") - 1, len(ports) - 1)]

    runtime.forward = forward

    orig_run = runtime.run

    async def run(code, **kwargs):
        if "BC_ALIVE" in code:
            runtime.calls.append("alive")
            return "BC_ALIVE 1"
        return await orig_run(code, **kwargs)

    runtime.run = run

    history_attempts = 0
    view_attempts = 0

    def flaky_http(req):
        nonlocal history_attempts, view_attempts
        url = req.url
        if url.path == "/history/abcd":
            history_attempts += 1
            if history_attempts == 1:
                assert url.port == 29001
                raise httpx.ConnectError("All connection attempts failed", request=req)
            assert url.port == 29002
            runtime.calls.append(f"history@{url.port}")
            return httpx.Response(200, json={"abcd": {"status": {"completed": True}, "outputs": {
                "1": {"images": [{"filename": "image.png", "type": "output", "subfolder": "dir"}]}
            }}})
        if url.path == "/view":
            view_attempts += 1
            if view_attempts == 1:
                assert url.port == 29002
                raise httpx.ConnectError("All connection attempts failed", request=req)
            assert url.port == 29003
            runtime.calls.append(f"view@{url.port}")
            return httpx.Response(200, content=b"recovered", headers={"content-type": "image/png"})
        return runtime.http(req)

    async def check():
        engine = InferenceEngine(runtime, ConfigStore(tmp_path), transport=httpx.MockTransport(flaky_http))
        await engine.load_model(model, model["variants"][0])
        engine._adapter._allow_test_reconnect = True
        jobs = JobManager(engine, GalleryManager(), EventHub())
        cfg = {"localOutputDir": str(tmp_path / "output"), "backupToDrive": False}
        job = await jobs.submit(model, model["variants"][0], "t2i", {"prompt": "hello", "seed": 42}, cfg)
        await jobs.drain()
        actual = jobs.jobs[job.id]
        assert actual.status == "completed", actual
        assert Path(actual.localOutputPath).read_bytes() == b"recovered"
        assert engine.port == 29003
        assert "alive" in runtime.calls
        assert runtime.reset_calls >= 1
        assert runtime.active_updates == [
            (model["id"], "fp16", 29002),
            (model["id"], "fp16", 29003),
        ]
        await engine.aclose()

    asyncio.run(check())


@pytest.mark.parametrize("variant_id", ["int8", "fp8"])
def test_minimax_h3_builtin_workflows_cover_all_tasks_and_variants(tmp_path, variant_id):
    """验证 MiniMax H3 两个量化变体均可无障碍通过 preflight 并编译全部 4 个内置推理图。"""
    from bettercolab_backend.recipe_manager import RecipeManager
    from conftest import CONTRACT_ROOT

    recipes = RecipeManager(CONTRACT_ROOT)
    manifest, variant = recipes.variant("minimax-h3", variant_id)
    engine = InferenceEngine(FixtureRuntime(model_id="minimax-h3"), ConfigStore(tmp_path))
    engine.preflight(manifest, variant)

    graphs = load_graphs(tmp_path, manifest, variant)
    assert set(graphs) == {"t2v", "i2v", "flf2v", "ref2v"}

    t2v_no_audio = compile_graph(graphs["t2v"], variant, {
        "prompt": "sunlit ocean waves", "resolution": "1280x720",
        "durationSec": 4, "steps": 20, "withAudio": False, "seed": 7,
    })
    assert "fl2va" in t2v_no_audio["1"]["inputs"]["unet_name"]
    assert t2v_no_audio["5"]["class_type"] == "MiniMaxH3ImageToVideo"
    assert t2v_no_audio["5"]["inputs"]["width"] % 32 == 0
    assert t2v_no_audio["5"]["inputs"]["height"] % 32 == 0
    assert t2v_no_audio["5"]["inputs"]["length"] % 17 == 5
    assert "audio" not in t2v_no_audio["13"]["inputs"]

    i2v = compile_graph(graphs["i2v"], variant, {
        "firstFrame": "first.png", "prompt": "gentle camera pan",
        "resolution": "960x540", "durationSec": 5, "withAudio": True, "seed": 9,
    })
    assert i2v["15"]["inputs"]["image"] == "first.png"
    assert i2v["5"]["inputs"]["width"] == 960 and i2v["5"]["inputs"]["height"] == 544
    assert "audio" in i2v["13"]["inputs"]

    flf2v = compile_graph(graphs["flf2v"], variant, {
        "firstFrame": "a.png", "lastFrame": "b.png",
        "prompt": "smooth morph", "durationSec": 5, "seed": 11,
    })
    assert flf2v["15"]["inputs"]["image"] == "a.png"
    assert flf2v["16"]["inputs"]["image"] == "b.png"
    assert flf2v["5"]["inputs"]["first_frame"] == ["15", 0]
    assert flf2v["5"]["inputs"]["last_frame"] == ["16", 0]

    ref2v = compile_graph(graphs["ref2v"], variant, {
        "refImage": "hero.png", "prompt": "walking in rain",
        "durationSec": 5, "seed": 13,
    })
    assert "ref2va" in ref2v["1"]["inputs"]["unet_name"]
    assert ref2v["5"]["class_type"] == "MiniMaxH3ReferenceToVideo"
    assert ref2v["5"]["inputs"]["prompt"].startswith("<Picture 1>")
    assert ref2v["5"]["inputs"]["ref_images.ref_image_1"] == ["15", 0]


def test_capability_transport_repair_without_relaunch(tmp_path, models, monkeypatch):
    from bettercolab_backend.inference_engine import ComfyUIAdapter
    model = models[0][0]
    _graph(tmp_path, model)
    runtime = FixtureRuntime()
    async def reset():
        runtime.calls.append("reset")
    runtime.reset_forward = reset
    def handle(req):
        if req.url.path == "/object_info" and "reset" not in runtime.calls:
            raise httpx.ReadError("transient")
        return runtime.http(req)
    monkeypatch.setattr(ComfyUIAdapter, "_can_reconnect", lambda self: True)
    engine = InferenceEngine(runtime, ConfigStore(tmp_path), transport=httpx.MockTransport(handle))
    async def run():
        assert await engine.load_model(model, model["variants"][0]) == 29001
        assert runtime.calls.count("launch") == 1 and runtime.calls.count("forward") == 2
        await engine.unload_current()
    asyncio.run(run())
