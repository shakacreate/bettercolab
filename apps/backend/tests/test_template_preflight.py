from copy import deepcopy

import pytest

from bettercolab_backend.service import _require_staged_pins


def test_unresolved_templates_cannot_start_remote_deploy():
    manifest = {
        "recipeStatus": "template_needs_pin",
        "pinnedEnv": {"engineCommit": "a" * 16, "customNodes": [{"commit": "c" * 40}]},
    }
    variant = {"files": [{"downloadUrl": "https://huggingface.co/a/b/resolve/main/c.safetensors"}]}
    with pytest.raises(ValueError, match="Git"):
        _require_staged_pins(manifest, variant)
    pinned = deepcopy(manifest)
    pinned["pinnedEnv"]["engineCommit"] = "a" * 40
    with pytest.raises(ValueError, match="Hugging Face"):
        _require_staged_pins(pinned, variant)
    variant["files"][0]["downloadUrl"] = "https://huggingface.co/a/b/resolve/" + "b" * 40 + "/c.safetensors"
    assert _require_staged_pins(pinned, variant) is None
    assert pinned["recipeStatus"] == "template_needs_pin"
    variant["files"][0]["downloadUrl"] += "?token=reject"
    with pytest.raises(ValueError):
        _require_staged_pins(pinned, variant)


def test_start_runs_preflight_before_verify_even_when_connected(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from bettercolab_backend.config import ConfigStore
    from bettercolab_backend.recipe_manager import RecipeManager
    from bettercolab_backend.service import BetterColabService
    from bettercolab_backend.ws_hub import EventHub
    from conftest import CONTRACT_ROOT

    class ConnectedRuntime:
        async def status(self):
            return {"state": "connected"}

        def begin_activity(self):
            pass

        def end_activity(self):
            pass

    calls = []

    class UnexpectedDeployer:
        models_dir = "/content/drive/MyDrive/BetterColab/models"

        async def verify(self, manifest, variant):
            calls.append(("verify", manifest["id"]))
            pytest.fail("preflight 失败时不应继续发起远端 Drive 权重扫描")

    class BlockingEngine:
        current = None
        port = None

        def preflight(self, manifest, variant):
            calls.append(("preflight", manifest["id"]))
            raise ValueError("缺少与当前版本匹配的推理图")

        async def aclose(self):
            pass

    async def scenario():
        recipes = RecipeManager(CONTRACT_ROOT)
        svc = BetterColabService(
            ConnectedRuntime(),
            ConfigStore(tmp_path / "cfg"),
            recipes,
            EventHub(CONTRACT_ROOT),
            auth=SimpleNamespace(status=lambda: asyncio.sleep(0, result={"authenticated": True, "driveMounted": True})),
            deployer=UnexpectedDeployer(),
            engine=BlockingEngine(),
        )
        with pytest.raises(ValueError, match="推理图"):
            await svc.start("minimax-h3", "int8")
        assert calls == [("preflight", "minimax-h3")]

    asyncio.run(scenario())
