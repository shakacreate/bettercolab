"""Offline contracts, billing boundaries and remote transfer tests."""
import asyncio
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tarfile
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError

from bettercolab_backend import cloud, cloud_worker as worker
from bettercolab_backend.main import create_app
from bettercolab_backend.service import BetterColabService, MaintenanceConflict
from test_api_contract import validate_response


def test_api_offline(tmp_path):
    app = create_app(state_dir=tmp_path)
    with TestClient(app, base_url="http://localhost:8765") as client:
        path = "/api/v1/cloud/models"
        rows = validate_response(client.get(path), path, "get", 200).json()["models"]
        assert {"phi-4", "qwen3.5-9b", "gpt-oss-20b"} <= {r["id"] for r in rows}
        path = "/api/v1/cloud/run"
        validate_response(client.post(path, json={"modelId": "phi-4", "seed": True}), path, "post", 409)
        validate_response(client.post(path, json={"modelId": "other", "seed": True}), path, "post", 400)
        assert client.get("/api/v1/colab/status").json()["state"] == "disconnected"


@pytest.mark.parametrize("provider", ["runpod", "vast"])
def test_read_only_credential_and_execution(monkeypatch, tmp_path, provider):
    machine = {"id": 1, "actual_status": "running", "ssh_host": "ssh.vast.ai", "ssh_port": 1122}
    pod = {"id": "a", "status": "RUNNING", "ssh": {"direct": {"host": "pod.example.com", "port": 22}},
           "env": {"hidden": "PRIVATE_ENV"}}
    async def get(self, url, headers):
        assert url == cloud.ENDPOINTS[provider] and headers == {"Authorization": "Bearer demo-value"}
        return httpx.Response(200, request=httpx.Request("GET", url), json={"pods": [pod], "instances": [machine]})
    async def ssh(addr, code):
        assert addr[1] in ("pod.example.com", "ssh.vast.ai") and "demo-value" not in code
        compile(code, "<ssh-stdin>", "exec")
        return 'BC_CLOUD {"cacheHit":true,"text":"done"}'
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(cloud, "ssh_run", ssh)
    with TestClient(create_app(state_dir=tmp_path), base_url="http://localhost:8765") as client:
        path = "/api/v1/cloud/instances"
        response = client.post(path, json={"provider": provider, "apiKey": "demo-value"})
        rows = validate_response(response, path, "post", 200).json()["instances"]
        assert "PRIVATE_ENV" not in response.text and "demo-value" not in response.text
        path = "/api/v1/cloud/run"
        data = dict(modelId="phi-4", target=rows[0]["target"], prompt="PRIVATE_QUERY")
        assert validate_response(client.post(path, json=data), path, "post", 200).json()["text"] == "done"
        data["target"] = "1" * 32
        assert client.post(path, json=data).status_code == 400
        logs = client.get("/api/v1/logs").text + client.get("/api/v1/config").text
        assert "PRIVATE_QUERY" not in logs and "demo-value" not in logs


@pytest.mark.parametrize("remote", ["../path", "store:../x", "-vv", "bad;cmd", ":s3:", "d:bucket/key"])
def test_alias_rejected(remote):
    with pytest.raises(ValidationError):
        cloud.Run(remote=remote, modelId="phi-4")


def test_cloud_activity_preserves_instance():
    async def run():
        calls = []
        async def execute(code, timeout):
            assert calls == ["begin"] and timeout == 7200
            compile(code, "<kernel>", "exec")
            return 'BC_CLOUD {"text":"ok","cacheHit":false}\n'
        rt = SimpleNamespace(status=AsyncMock(return_value={"state": "connected"}),
                             begin_activity=lambda: calls.append("begin"), end_activity=lambda: calls.append("end"),
                             provider=SimpleNamespace(run=execute))
        svc = BetterColabService(rt, SimpleNamespace(get=lambda: SimpleNamespace(driveModelsRoot="/x")),
                                 None, None, deployer=object(), engine=SimpleNamespace(current=None),
                                 jobs=SimpleNamespace(busy=False))
        c = cloud.Cloud(svc)
        req = cloud.Run(modelId="phi-4", prompt="hello")
        assert (await c.run(req))["text"] == "ok"
        assert calls == ["begin", "end"]
        svc.engine.current = ("wan-2.1", "1.3b-bf16")
        with pytest.raises(MaintenanceConflict):
            await c.run(req)
        assert calls == ["begin", "end"]
    asyncio.run(run())


def job(tmp_path):
    return {"spec": {"filename": "test.gguf", "sizeBytes": 3, "source": "test", "revision": "abc",
                     "sha256": hashlib.sha256(b"abc").hexdigest()},
            "root": str(tmp_path / "Drive"), "remote": "", "seed": True}


def test_drive_fill_verified_reuse_and_corruption(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "download", lambda url, p, size: p.write_bytes(b"abc"))
    j = job(tmp_path)
    path, hit = worker.weight(j, tmp_path)
    assert not hit and path.read_bytes() == b"abc"
    j["seed"] = False
    assert worker.weight(j, tmp_path)[1]
    path.write_bytes(b"bad")
    with pytest.raises(worker.Failure, match="CORRUPT"):
        worker.weight(j, tmp_path)
    assert (Path(j["root"]) / "gguf" / "test.gguf").read_bytes() == b"abc"


def test_cloud_copy_no_fallback_or_damaged_file(tmp_path, monkeypatch):
    j = dict(job(tmp_path), remote="remote:bucket", seed=False)
    monkeypatch.setattr(worker.shutil, "which", lambda name: name)
    def copy(args, **options):
        assert args[2] == "remote:bucket/BetterColab/models/gguf/test.gguf" and "--immutable" in args
        Path(args[3]).write_bytes(b"bad")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(worker.subprocess, "run", copy)
    with pytest.raises(worker.Failure, match="HASH"):
        worker.weight(j, tmp_path)
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(worker.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=3))
    with pytest.raises(worker.Failure, match="STORAGE"):
        worker.weight(j, tmp_path)


def test_locked_runtime_no_archive_traversal(tmp_path):
    archive = tmp_path / "bundle.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in ["../ignored", "folder/llama-completion", "folder/libllama.so"]:
            item = tarfile.TarInfo(name)
            item.size = 3
            tar.addfile(item, io.BytesIO(b"abc"))
    spec = {"sizeBytes": archive.stat().st_size, "url": "https://example.com/bundle.tar.gz",
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    work = tmp_path / "work"
    work.mkdir()
    assert worker.runtime([spec], tmp_path, work).read_bytes() == b"abc"
    assert not (tmp_path / "ignored").exists()


def test_comfy_ssd_default_off_and_hash_gate(tmp_path, monkeypatch):
    from bettercolab_backend.deployer import _SSD_COPY, build_install_script
    from conftest import CONTRACT_ROOT
    manifest = json.loads((CONTRACT_ROOT / "shared/recipes/catalog.v1.json").read_text(encoding="utf-8"))["models"][0]
    variant = manifest["variants"][0]
    assert "BC_SSD" not in build_install_script(manifest, variant)
    script = build_install_script(manifest, variant, cache_on_ssd=True)
    assert script.index("BC_SSD") < script.index("BC_ENV_REUSED")
    assert variant["files"][0]["sha256"] in script
    ctx = {}
    exec(_SSD_COPY, ctx)
    source = tmp_path / "drive"
    source.write_bytes(b"abc")
    dst = tmp_path / "ssd"
    dst.mkdir()
    original = Path.stat
    def mode(self, *a, **kw):
        if self == dst:
            return SimpleNamespace(st_uid=1, st_mode=0o040700)
        return original(self, *a, **kw)
    monkeypatch.setattr(Path, "stat", mode)
    monkeypatch.setattr(ctx["os"], "getuid", lambda: 1, raising=False)
    monkeypatch.setattr(ctx["shutil"], "disk_usage", lambda _: SimpleNamespace(free=20 << 30))
    sha = hashlib.sha256(b"abc").hexdigest()
    rows = [(str(source), 3, sha)]
    assert ctx["cache_files"](dst, rows)
    source.unlink()
    assert ctx["cache_files"](dst, rows)
    (dst / sha).write_bytes(b"xyz")
    with pytest.raises(ValueError, match="SHA-256"):
        ctx["cache_files"](dst, rows)
    (dst / sha).unlink()
    monkeypatch.setattr(ctx["shutil"], "disk_usage", lambda _: SimpleNamespace(free=1))
    assert not ctx["cache_files"](dst, rows)
