"""Checks the same byte/sidecar gate used by the Colab verify command."""
import hashlib
import os

from bettercolab_backend import weight_verifier as wv
from bettercolab_backend.deployer import build_install_script
from bettercolab_backend.weight_verifier import verify_weights
from conftest import fake_manifest


def test_verify_passes_exact_bytes(models, tmp_path):
    manifests, blobs = models
    model = manifests[0]
    variant = model["variants"][0]
    for weight in variant["files"]:
        local = tmp_path / weight["driveRelativePath"]
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(blobs[weight["filename"]])
    check = verify_weights(tmp_path, model, variant)
    assert check["passed"] is True
    assert check["verifiedCount"] == check["totalCount"] == 2
    assert check["missingBytes"] == 0
    assert all(item["status"] == "verified"
               and item["actualBytes"] == item["expectedBytes"]
               for item in check["files"])


def test_fast_receipt_skips_full_hash_catches_tamper_and_supports_deep(tmp_path, monkeypatch):
    large_blob = b"A" * (512 << 10)
    model = fake_manifest("fast-model", {"big.bin": large_blob})
    variant = model["variants"][0]
    spec = variant["files"][0]
    spec["sha256"] = hashlib.sha256(large_blob).hexdigest()

    weight_path = tmp_path / spec["driveRelativePath"]
    weight_path.parent.mkdir(parents=True, exist_ok=True)
    weight_path.write_bytes(large_blob)

    calls = []
    real_digest_matches = wv._digest_matches

    def spy_digest(path, file_spec, **kwargs):
        calls.append(path.name)
        return real_digest_matches(path, file_spec, **kwargs)

    monkeypatch.setattr(wv, "_digest_matches", spy_digest)

    events_first = []
    first = verify_weights(tmp_path, model, variant, on_progress=events_first.append)
    assert first["passed"] is True
    assert calls == ["big.bin"]
    assert events_first[-1] == {
        "event": "verify.progress",
        "index": 1,
        "total": 1,
        "filename": "big.bin",
        "mode": "full",
        "status": "verified",
    }
    assert events_first[0]["status"] == "hashing" and events_first[0]["percent"] == 0.0

    calls.clear()
    events_fast = []
    second = verify_weights(tmp_path, model, variant, on_progress=events_fast.append)
    assert second["passed"] is True
    assert calls == []
    assert events_fast == [{
        "event": "verify.progress",
        "index": 1,
        "total": 1,
        "filename": "big.bin",
        "mode": "fast",
        "status": "verified",
    }]

    # 保持相同大小和相同 mtime_ns，只改开头几个字节，验证 sampleSha256 拦截后触发完整失败判定
    original_stat = weight_path.stat()
    tampered = b"B" * 16 + large_blob[16:]
    weight_path.write_bytes(tampered)
    os.utime(weight_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    calls.clear()
    tampered_report = verify_weights(tmp_path, model, variant)
    assert tampered_report["passed"] is False
    assert tampered_report["files"][0]["status"] == "hash_mismatch"
    assert calls == ["big.bin"]

    # 恢复合法内容后测试 deep=True 强制执行全量哈希
    weight_path.write_bytes(large_blob)
    assert verify_weights(tmp_path, model, variant)["passed"] is True
    calls.clear()
    deep_events = []
    deep_report = verify_weights(tmp_path, model, variant, deep=True, on_progress=deep_events.append)
    assert deep_report["passed"] is True
    assert calls == ["big.bin"]
    assert deep_events[0]["mode"] == "full"


def test_build_install_script_uses_local_ssd_cache_not_drive(models):
    manifest = models[0][0]
    script = build_install_script(manifest, manifest["variants"][0])
    assert 'pip_cache=/tmp/bettercolab-pip-cache' in script
    assert '/content/drive/MyDrive/BetterColab/.pip-cache' not in script
    assert '--cache-dir="$pip_cache"' in script
    assert '--progress-bar=off' in script
    assert 'uv pip install --no-config --python="$stage/venv/bin/python"' in script


def test_per_file_receipt_persists_when_later_file_missing_and_chunk_progress(tmp_path, monkeypatch):
    blob_a = b"X" * (256 << 10)
    blob_b = b"Y" * (64 << 10)
    model = fake_manifest("chunk-model", {"a.bin": blob_a, "b.bin": blob_b})
    variant = model["variants"][0]
    variant["files"][0]["sha256"] = hashlib.sha256(blob_a).hexdigest()
    variant["files"][1]["sha256"] = hashlib.sha256(blob_b).hexdigest()

    path_a = tmp_path / variant["files"][0]["driveRelativePath"]
    path_a.parent.mkdir(parents=True, exist_ok=True)
    path_a.write_bytes(blob_a)

    # 故意缺少 b.bin，验证 a.bin 校验通过后已立即持久化，且大文件读取有分块进度
    monkeypatch.setattr(wv, "_HASH_REPORT_STEP", 64 << 10)
    progress = []
    partial = verify_weights(tmp_path, model, variant, on_progress=progress.append)
    assert partial["passed"] is False
    assert partial["files"][0]["status"] == "verified"
    assert partial["files"][1]["status"] == "missing"
    hashing_pcts = [e["percent"] for e in progress if e.get("status") == "hashing"]
    assert hashing_pcts and hashing_pcts[0] == 0.0 and len(hashing_pcts) >= 2

    # 补齐 b.bin 后再次校验：a.bin 直接命中快速凭证，仅 b.bin 走全量哈希
    (tmp_path / variant["files"][1]["driveRelativePath"]).write_bytes(blob_b)
    hashed_files = []
    real_digest = wv._digest_matches

    def track_digest(path, spec, **kwargs):
        hashed_files.append(path.name)
        return real_digest(path, spec, **kwargs)

    monkeypatch.setattr(wv, "_digest_matches", track_digest)
    final = verify_weights(tmp_path, model, variant)
    assert final["passed"] is True
    assert hashed_files == ["b.bin"]


def test_deploy_skips_duplicate_verify_when_already_loaded(tmp_path, models):
    import asyncio
    from types import SimpleNamespace
    from bettercolab_backend.config import ConfigStore
    from bettercolab_backend.recipe_manager import RecipeManager
    from bettercolab_backend.service import BetterColabService
    from conftest import CONTRACT_ROOT, Recorder

    manifests, blobs = models
    manifest = manifests[0]
    variant = manifest["variants"][0]
    checks = []

    class FakeDeployer:
        models_dir = str(tmp_path)

        async def verify(self, m, v):
            checks.append((m["id"], v["id"]))
            return {
                "modelId": m["id"],
                "variantId": v["id"],
                "passed": True,
                "verifiedCount": len(v["files"]),
                "totalCount": len(v["files"]),
                "missingBytes": 0,
                "checkedAt": "2026-12-18T00:00:00Z",
                "files": [
                    {
                        "fileId": f["id"],
                        "filename": f["filename"],
                        "drivePath": str(tmp_path / f["driveRelativePath"]),
                        "expectedBytes": f["sizeBytes"],
                        "actualBytes": f["sizeBytes"],
                        "hasPartFile": False,
                        "status": "verified",
                    }
                    for f in v["files"]
                ],
            }

        async def install(self, m, v, **kwargs):
            raise AssertionError("already loaded model must not re-install")

    class FakeEngine:
        current = (manifest["id"], variant["id"])
        port = 2522

        async def aclose(self):
            pass

    class FakeRuntime:
        async def status(self):
            return {"state": "connected", "gpuTier": "L4"}

        def begin_activity(self):
            pass

        def end_activity(self):
            pass

        def set_active(self, *args):
            pass

    cfg = ConfigStore(tmp_path / "cfg")
    recipes = RecipeManager(contracts_root=CONTRACT_ROOT, manifests=manifests, custom_dir=tmp_path / "custom")
    svc = BetterColabService(
        FakeRuntime(),
        cfg,
        recipes,
        Recorder(),
        auth=SimpleNamespace(status=lambda: asyncio.sleep(0, result={"authenticated": True, "driveMounted": True})),
        deployer=FakeDeployer(),
        engine=FakeEngine(),
        jobs=SimpleNamespace(busy=False, drain=lambda: asyncio.sleep(0)),
    )

    async def scenario():
        await svc.start(manifest["id"], variant["id"])
        await svc.drain()

    asyncio.run(scenario())
    # 只在 start() 校验一次，_deploy() 不再对已加载模型重复二次校验
    assert len(checks) == 1
