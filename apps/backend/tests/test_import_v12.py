"""校验导入边界、持久化、运行时刷新及 Drive 授权引导。"""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from bettercolab_backend.auth import AuthManager, ProviderError
from bettercolab_backend.inference_engine import _parameters
from bettercolab_backend.main import create_app
from bettercolab_backend.recipe_manager import RecipeManager
from bettercolab_backend.workflow_import import parse_api
from bettercolab_backend.workflows import compile_graph, load_graphs, node
from test_api_contract import validate_response


@pytest.fixture
def example():
    manifest, variant = RecipeManager().variant("flux-1-dev", "fp8")
    graph = {
        "1": node("CheckpointLoaderSimple", ckpt_name=variant["files"][0]["filename"]),
        "2": node("CLIPTextEncode", clip=["1", 1], text="飞鸟"),
        "3": node("EmptySD3LatentImage", width=768, height=768, batch_size=1),
        "4": node("KSampler", positive=["2", 0], negative=["2", 0], model=["1", 0], latent_image=["3", 0],
                  steps=12, seed=1, cfg=1.0, denoise=1, sampler_name="euler", scheduler="simple"),
        "5": node("VAEDecode", samples=["4", 0], vae=["1", 2]),
        "6": node("SaveImage", images=["5", 0], filename_prefix="sample"),
    }
    return manifest, variant, graph


@pytest.mark.parametrize("bad", ["unknown", "website", "unsafe", "cycle", "outside", "link", "bypass"])
def test_reject_unsafe_json(example, bad):
    m, v, g = example
    if bad == "unknown":
        g["4"]["class_type"] = "ExecutePython"
    elif bad == "website":
        g["2"]["inputs"]["text"] = "https://example.invalid/weight"
    elif bad == "unsafe":
        g["6"]["inputs"]["filename_prefix"] = "../outside"
    elif bad == "cycle":
        g["2"]["inputs"]["clip"] = ["4", 0]
    elif bad == "outside":
        g["1"]["inputs"]["ckpt_name"] = "outside.safetensors"
    elif bad == "link":
        g["1"]["inputs"]["ckpt_name"] = ["2", 0]
    else:
        g["2"]["inputs"]["text"] = "$param.seed"
    with pytest.raises(ValueError):
        parse_api(g, m, v)


def test_import_restart_and_bind(tmp_path, example):
    m, v, graph = example
    url = "/api/v1/workflows"
    payload = {"modelId": m["id"], "variantId": v["id"], "graph": graph}
    for _ in range(2):
        with TestClient(create_app(state_dir=tmp_path), base_url="http://localhost:8765") as client:
            result = validate_response(client.post(url, json=payload), url, "post", 200)
            key = result.json()["taskId"]
            models = client.get("/api/v1/models").json()["models"]
            selected = next(row["manifest"] for row in models if row["manifest"]["id"] == m["id"])
            assert sum(t["id"] == key for t in selected["tasks"]) == 1
            task = next(t for t in selected["tasks"] if t["id"] == key)
            params = _parameters(task, {"n2_text": "飞鱼", "n4_steps": 24, "seed": 31}, "T4")
            bound = compile_graph(load_graphs(tmp_path, selected, v)[key], v, params)
            assert bound["1"]["inputs"]["ckpt_name"] == v["files"][0]["filename"]
            assert bound["2"]["inputs"]["text"] == "飞鱼"
            assert bound["4"]["inputs"]["steps"] == 24 and bound["4"]["inputs"]["seed"] == 31
    assert len(list(tmp_path.rglob("import-*.json"))) == 1


def test_custom_oauth_refresh_and_drive(tmp_path, monkeypatch):
    async def run():
        auth = AuthManager(tmp_path, client=Mock(), browser=Mock(return_value=True))
        auth._restored = True
        auth._tokens = {"subject": "a", "bound": True, "client_id": "same", "refresh_token": True}
        monkeypatch.setattr(auth, "_desktop_config", lambda: {"client_id": "changed"})
        auth._exchange = AsyncMock(return_value={"access_token": True})
        auth._identity = AsyncMock(return_value={"sub": "b"})
        auth._verify_colab = AsyncMock()
        auth._persist = AsyncMock()
        with pytest.raises(ProviderError, match="客户端已更换"):
            await auth.access_token()
        auth._exchange.assert_not_called()
        monkeypatch.setattr(auth, "_desktop_config", lambda: {"client_id": "same"})
        with pytest.raises(ProviderError, match="账号不匹配"):
            await auth.access_token()
        auth._persist.assert_not_called()
        auth._identity.return_value = {"sub": "a"}
        await auth.access_token()
        auth._persist.assert_awaited_once()
        auth._verify_colab.assert_awaited_once()
        with pytest.raises(ProviderError):
            await auth.approve_drive("https://drive.google.com.example.invalid/")
        auth._open_browser.assert_not_called()
        await auth.approve_drive("https://accounts.google.com/")
        auth._open_browser.assert_called_once()
    asyncio.run(run())
