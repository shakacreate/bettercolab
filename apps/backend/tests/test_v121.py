"""Offline regressions for model switching, billing boundaries and the local writer."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from bettercolab_backend import provider, local_llm, runtime_tools
from bettercolab_backend.auth import ProviderError
from bettercolab_backend.colab_runtime import RuntimeManager
from bettercolab_backend.inference_engine import ComfyUIAdapter, _parameters
from bettercolab_backend.main import create_app
from bettercolab_backend.workflows import compile_graph, load_graphs
from bettercolab_backend.ws_hub import EventHub
from conftest import CONTRACT_ROOT
from test_api_contract import validate_response

H3, WAN = json.loads((CONTRACT_ROOT / "shared/recipes/catalog.v1.json").read_text(encoding="utf-8"))["models"][:2]


@pytest.mark.parametrize("task", H3["tasks"], ids=lambda x: x["id"])
def test_portrait_all_tasks(tmp_path, task):
    variant = H3["variants"][0]
    graph = load_graphs(tmp_path, H3, variant)[task["id"]]
    params = {"prompt": "sunset", "firstFrame": "a.png", "lastFrame": "b.png", "refImage": "c.png",
              "resolution": "720x1280", "seed": 42}
    inputs = compile_graph(graph, variant, params)["5"]["inputs"]
    assert (inputs["width"], inputs["height"]) == (704, 1280)
    assert {"960x540", "720x1280", "768x768"} <= {o["value"] for f in task["inputs"]
                                                      if f["key"] == "resolution" for o in f["options"]}


@pytest.mark.parametrize("mode,author", [("face", "UntMods"), ("person", "akatz-ai")])
def test_swap_graph_requires_both_inputs_and_pinned_adapter(tmp_path, mode, author):
    ref = H3["tasks"][-1]
    params = dict(editMode=mode, refImage="id.png", prompt="left", keepSourceAudio=True)
    with pytest.raises(ValueError):
        _parameters(ref, params, "L4")
    values = _parameters(ref, {**params, "refVideo": "scene.mp4"}, "L4")
    for variant in H3["variants"]:
        entry = next(f for f in variant["files"] if f["id"] == "h3-" + mode)
        assert author in entry["downloadUrl"] and len(entry["sha256"]) == 64 and entry["sizeBytes"] > 0
        template = load_graphs(tmp_path, H3, variant)["ref2v"]
        graph = compile_graph(template, variant, values)
        assert graph["20"]["inputs"]["lora_name"] == entry["filename"]
        assert graph["6"]["inputs"]["model"] == graph["9"]["inputs"]["model"] == ["20", 0]
        assert graph["13"]["inputs"]["audio"] == ["18", 1]
        assert "<Video 1>" in graph["5"]["inputs"]["prompt"]
        assert "<Picture 1>" in graph["5"]["inputs"]["prompt"]
        assert "20" not in compile_graph(template, variant, {**values, "editMode": "reference"})


def test_t4_default_reduces_work_but_respects_user(tmp_path):
    task, variant = WAN["tasks"][0], WAN["variants"][0]
    graph = load_graphs(tmp_path, WAN, variant)["t2v"]
    for overrides, expected in [({}, (832, 49, 18)), (dict(resolution="1280x720", durationSec=5, steps=28), (1280, 81, 28))]:
        bound = compile_graph(graph, variant, _parameters(task, {"prompt": "x", **overrides}, "T4"))
        video = bound["6"]["inputs"]
        assert (video["width"], video["length"], bound["7"]["inputs"]["steps"]) == expected


@pytest.mark.parametrize("minutes", [5, 10, 20, 30])
def test_idle_and_gpu_sample(minutes):
    async def run():
        now = [0]
        rt = RuntimeManager(object(), SimpleNamespace(get=lambda: {"idleTimeoutMinutes": minutes}), EventHub(CONTRACT_ROOT), clock=lambda: now[0])
        rt._state, rt._gpu = "connected", "T4"
        rt.begin_activity()
        now[0] += 14000
        assert rt._idle() == minutes * 60
        rt.end_activity()
        now[0] += 1
        assert rt._idle() == minutes * 60 - 1
        rt._accept_sample({"vramUsedGb": 9.9, "gpuUtilization": 97})
        assert rt._snapshot()["gpuUtilization"] == 97
        await rt._publish()
        rt._accept_sample({"vramUsedGb": 9.9, "gpuUtilization": 101})
        assert "gpuUtilization" not in rt._snapshot()
    asyncio.run(run())


@pytest.mark.parametrize("gpu,rate,rows,success", [
    ("T4", 0, [], True), ("L4", 0, [], False), ("T4", 1, [], False), ("T4", 0, [{}], False)])
def test_t4_still_checks_existing_instances(tmp_path, gpu, rate, rows, success):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("network"))) as client:
            p = provider.ColabProvider(SimpleNamespace(), tmp_path, client=client)
            p._cu_info = lambda: asyncio.sleep(0, result=({}, (0, rate)))
            async def read(method, path, **kwargs):
                assert method == "GET" and path == "/tun/m/assignments"
                return {"assignments": rows}
            p._google = read
            if success:
                await p._preflight(gpu)
            else:
                with pytest.raises(ProviderError):
                    await p._preflight(gpu)
    asyncio.run(run())


@pytest.mark.parametrize("before", [True, False])
def test_handshake_timeout_does_not_replay_commands(tmp_path, monkeypatch, before):
    opens, sends = [], []
    class Socket:
        async def send(self, message):
            sends.append(message)
            if not before:
                raise TimeoutError
            self.mid = json.loads(message)["header"]["msg_id"]
            self.frames = ["execute_reply", "status"]

        async def recv(self):
            return json.dumps({"parent_header": {"msg_id": self.mid}, "msg_type": self.frames.pop(0),
                               "content": {"execution_state": "idle", "status": "ok"}})

    @asynccontextmanager
    async def connect(url, **kwargs):
        opens.append(url)
        if before and len(opens) == 1:
            raise TimeoutError
        yield Socket()

    monkeypatch.setattr(provider, "ws_connect", connect)
    monkeypatch.setattr(provider, "_KERNEL_RETRY_DELAY", 0)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("network"))) as c:
            p = provider.ColabProvider(SimpleNamespace(), tmp_path, client=c)
            p._runtime = provider.Runtime("our-endpoint", "https://test.prod.colab.dev", "fixture", "T4", "T4",
                                          token_expires_at=9e12)
            p._kernel_ids["worker"] = "worker"
            if before:
                await p._execute("pass", slot="worker", timeout=5)
                assert len(opens) == 2 and opens[0] == opens[1]
            else:
                with pytest.raises(ProviderError):
                    await p._execute("pass", slot="worker", timeout=5)
                assert len(opens) == 1
            assert len(sends) == 1
    asyncio.run(run())


def test_sampling_eta_and_job_isolation(monkeypatch):
    import websockets.asyncio.client as ws
    async def run():
        adapter = ComfyUIAdapter(None, {})
        adapter.port = 1
        samples = []
        async def frames():
            for key, step in [("other", 7), ("mine", 1), ("mine", 1), ("mine", 2)]:
                await asyncio.sleep(.01)
                yield json.dumps({"type": "progress", "data": {"prompt_id": key, "value": step, "max": 1000}})
            adapter.port = None
        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield frames()
        async def collect(*args):
            samples.append(args)
        monkeypatch.setattr(ws, "connect", connect)
        await adapter._watch("mine", collect)
        assert len(samples) == 2 and samples[0][2] is None and samples[1][2] > 0
        assert set(adapter._last_steps) == {"mine"}
    asyncio.run(run())


def test_local_writer_contract_and_allowlist(tmp_path):
    app = create_app(state_dir=tmp_path, contracts_root=CONTRACT_ROOT)
    with TestClient(app, base_url="http://localhost:8765") as client:
        route = "/api/v1/local-llm"
        catalog = validate_response(client.get(route), route, "get", 200).json()
        assert len(catalog["models"]) == 4 and not any(i["installed"] for i in catalog["models"])
        assert client.post(route + "/download", json={"modelId": "../evil"}).status_code == 400
        assert client.post(route + "/generate", json={"modelId": "qwen3-0.6b", "prompt": "x"}).status_code == 400
        assert client.post(route + "/generate", json={"modelId": "x", "prompt": "x"*1201}).status_code == 422


@pytest.mark.parametrize("body", [b"abc", b"bad", b"ab", b"toolong"])
def test_atomic_verified_download(tmp_path, monkeypatch, body):
    spec = dict(filename="test.gguf", sizeBytes=3, sha256=hashlib.sha256(b"abc").hexdigest(),
                source="fake/fixture", revision="a" * 40)
    monkeypatch.setattr(local_llm, "MODELS", {"fixture": spec})
    real = httpx.AsyncClient
    def stub(req):
        assert req.url.host == "huggingface.co" and req.method == "GET"
        return httpx.Response(200, content=body)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(stub)))
    writer = local_llm.LocalLLM(tmp_path)
    if body == b"abc":
        assert asyncio.run(writer.install("fixture", ""))["models"][0]["installed"]
    else:
        with pytest.raises(ValueError):
            asyncio.run(writer.install("fixture", ""))
        assert not list(tmp_path.iterdir())


def test_packaged_tools_never_fall_back_to_path(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_tools.sys, "frozen", True, raising=False)
    monkeypatch.setattr(runtime_tools.sys, "executable", str(tmp_path / "worker.exe"))
    with pytest.raises(RuntimeError):
        runtime_tools.required("ssh")
    tool = tmp_path / "runtime/ssh.exe"
    tool.parent.mkdir()
    tool.touch()
    assert runtime_tools.required("ssh") == str(tool)


def test_long_render_extends_deadline_only_on_fresh_progress(monkeypatch):
    async def run():
        adapter = ComfyUIAdapter(None, {})
        adapter._ticket["mine"] = "video"
        adapter._last_steps = {}
        adapter.STALL_SECONDS = 20
        adapter.TOTAL_SECONDS = 26
        timers = []
        class Timer:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            def expired(self):
                return False
            def reschedule(self, deadline):
                timers.append(deadline)
        async def skip(_):
            pass
        start = asyncio.get_running_loop().time()
        samples = iter([2, 2, 50, None])
        async def history(path):
            val = next(samples)
            if val is None:
                return {"mine": {"status": {"completed": True}, "outputs": {}}}
            adapter._last_steps["mine"] = start + val
            return {}
        adapter._get = history
        adapter._artifact = lambda outputs, kind: kind
        monkeypatch.setattr(asyncio, "timeout", lambda seconds: Timer())
        monkeypatch.setattr(asyncio, "sleep", skip)
        assert await adapter.wait_result("mine", None) == "video"
        assert len(timers) == 2
        assert timers[0] == start + 22 and start + 26 <= timers[1] < start + 27
    asyncio.run(run())
