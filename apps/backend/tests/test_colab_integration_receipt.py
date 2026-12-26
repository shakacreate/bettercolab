"""Exercise the explicit smoke logic with fake loopback responses only."""
import hashlib
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest


_script = Path(__file__).resolve().parents[1] / "scripts" / "colab_integration.py"
_spec = importlib.util.spec_from_file_location("bettercolab_colab_integration", _script)
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)


@pytest.fixture
def fixture(tmp_path, models, monkeypatch):
    manifest = models[0][0]
    manifest["recipeStatus"] = "template_needs_pin"
    manifest["pinnedEnv"]["repoUrl"] = "https://github.com/fixture/engine"
    manifest["pinnedEnv"]["customNodes"][0]["repoUrl"] = "https://github.com/fixture/node"
    for weight in manifest["variants"][0]["files"]:
        weight["downloadUrl"] = "https://huggingface.co/fixture/model/resolve/" + "e" * 40 + "/" + weight["filename"]
    catalog = tmp_path / "candidate.json"
    catalog.write_text(json.dumps({"models": [manifest]}), encoding="utf-8")
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps({"modelId": "model-a", "variantId": "fp16",
                                    "taskId": "t2i", "params": {"prompt": "offline"}}))
    options = SimpleNamespace(live=True, allow_cu=True, render_request=job_file, catalog=catalog,
                              receipt_out=tmp_path / "receipt.json", model=None, variant=None,
                              port=8765, timeout=1, login=False, gpu="A100_40G", high_mem=False)
    artifact = tmp_path / "output.png"
    artifact.write_bytes(b"offline integration test sample")
    meta = tmp_path / "bettercolab_meta"
    meta.mkdir()
    (meta / "job-test.json").write_text("{}")

    class MockAPI:
        running = False
        exact_manifest = True
        passed_gate = True
        download_finishes = True
        actual_name = "NVIDIA A100-SXM4-40GB"

        def __init__(self):
            self.calls = []

        def open(self, request, timeout):
            u = urlsplit(request.full_url)
            assert u.hostname == "127.0.0.1" and u.port == options.port
            path = u.path.removeprefix("/api/v1")
            method = request.get_method()
            data = json.loads(request.data) if request.data else {}
            self.calls.append((method, path))
            if path == "/health":
                response = {"status": "ok"}
            elif path == "/colab/status":
                response = {"state": "connected" if self.running else "disconnected",
                            "gpuName": self.actual_name, "gpuTier": "A100_40G", "vramTotalGb": 40}
            elif path == "/models":
                served = dict(manifest)
                if not self.exact_manifest:
                    served["name"] = "different candidate"
                response = {"models": [{"manifest": served, "verifyByVariant": {
                    "fp16": {"passed": self.passed_gate, "verifiedCount": 2 if self.passed_gate else 1,
                             "totalCount": 2}
                }}]}
            elif path == "/auth/status":
                response = {"authenticated": True, "driveMounted": self.running}
            elif path == "/colab/connect":
                self.running = True
                response = {}
            elif path == "/colab/disconnect":
                self.running = False
                response = {}
            elif path == "/models/model-a/verify":
                assert self.running
                response = {"passed": self.passed_gate, "totalCount": 2,
                            "verifiedCount": 2 if self.passed_gate else 1}
            elif path == "/models/model-a/resume-missing":
                assert self.running and data == {"variantId": "fp16"}
                self.passed_gate = self.download_finishes
                response = {}
            elif path == "/deploy/start":
                assert self.running
                response = {}
            elif path == "/deploy/status":
                response = {"overallStatus": "ready", "targetModelId": "model-a", "targetVariantId": "fp16",
                            "stages": [{"id": name, "status": "done"}
                                       for name in ("auth", "instance", "drive", "verify", "deploy", "tunnel")]}
            elif (method, path) == ("POST", "/jobs"):
                assert data["backupToDrive"] is False
                response = {"id": "job-test"}
            elif (method, path) == ("GET", "/jobs"):
                response = {"jobs": [{"id": "job-test", "status": "completed", "localOutputPath": str(artifact),
                                      "modelId": "model-a", "variantId": "fp16", "taskId": "t2i"}]}
            elif path == "/config":
                response = {"localOutputDir": str(tmp_path)}
            else:
                raise AssertionError(f"unexpected API call: {method} {path}")
            return io.BytesIO(json.dumps(response).encode())

    client = MockAPI()
    monkeypatch.setattr(smoke, "build_opener", lambda *_: client)
    return options, client, manifest, artifact


def test_integration_receipt_dry_run_never_opens_network(fixture):
    options, client, *_ = fixture
    options.live = False
    smoke.run(options)
    assert not client.calls and not options.receipt_out.exists()
    options.live = True
    options.allow_cu = False
    with pytest.raises(smoke.SmokeFailure, match="--allow-cu"):
        smoke.run(options)
    assert not client.calls and not options.receipt_out.exists()


def test_receipt_publish_never_overwrites_existing_proof(tmp_path):
    target = tmp_path / "已有记录.json"
    target.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        smoke._save_receipt(target, {"job": "second"})
    assert target.read_bytes() == b"keep"
    assert not list(tmp_path.glob(".receipt-*.tmp"))


def test_integration_receipt_success_matches_manifest_and_artifact(fixture):
    options, client, manifest, artifact = fixture
    smoke.run(options)
    proof = json.loads(options.receipt_out.read_text())
    assert proof["live"] is True and proof["status"] == "completed"
    assert proof["manifestSha256"] == smoke._manifest_digest(manifest)
    assert proof["catalogSha256"] == hashlib.sha256(options.catalog.read_bytes()).hexdigest()
    assert proof["artifactSha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert proof["artifactPath"] == str(artifact.resolve()) and proof["artifactBytes"] == artifact.stat().st_size
    assert proof["gpuTier"] == "A100_40G" and proof["vramTotalGb"] == 40
    assert not client.running
    phases = [path for verb, path in client.calls if verb == "POST"]
    assert phases == ["/colab/connect", "/models/model-a/verify", "/deploy/start", "/jobs", "/colab/disconnect"]

    # Round-trip the actual producer output through the resolver's verifier.
    resolver_spec = importlib.util.spec_from_file_location(
        "bettercolab_recipe_pin_resolver", _script.with_name("recipe_pin_resolver.py")
    )
    resolver = importlib.util.module_from_spec(resolver_spec)
    sys.modules[resolver_spec.name] = resolver
    try:
        resolver_spec.loader.exec_module(resolver)
        scope = resolver.check_receipt(proof, manifest, proof["catalogSha256"])
        assert scope == "model-a/fp16/t2i on A100_40G"
        artifact.write_bytes(b"x" * proof["artifactBytes"])
        with pytest.raises(resolver.PinError, match="recorded SHA-256"):
            resolver.check_receipt(proof, manifest, proof["catalogSha256"])
    finally:
        sys.modules.pop(resolver_spec.name, None)


def test_integration_receipt_wrong_model_or_missing_weight_does_not_issue_proof(fixture):
    options, client, *_ = fixture
    client.exact_manifest = False
    with pytest.raises(smoke.SmokeFailure, match="exact candidate"):
        smoke.run(options)
    assert ("POST", "/colab/connect") not in client.calls
    assert not options.receipt_out.exists()
    client.exact_manifest = True
    client.passed_gate = False
    with pytest.raises(smoke.SmokeFailure, match="nothing was downloaded"):
        smoke.run(options)
    assert ("POST", "/deploy/start") not in client.calls and not options.receipt_out.exists()
    assert ("POST", "/colab/disconnect") in client.calls and not client.running


def test_explicit_download_rechecks_drive_before_deploy(fixture):
    options, client, *_ = fixture
    options.download_missing = True
    client.passed_gate = False
    smoke.run(options)
    assert [path for verb, path in client.calls if verb == "POST"] == [
        "/colab/connect", "/models/model-a/verify", "/models/model-a/resume-missing",
        "/models/model-a/verify", "/deploy/start", "/jobs", "/colab/disconnect"
    ]
    assert options.receipt_out.exists() and not client.running


def test_no_receipt_if_download_never_passes(fixture):
    options, client, *_ = fixture
    options.download_missing = True
    options.timeout = 0.01
    client.passed_gate = False
    client.download_finishes = False
    with pytest.raises(smoke.SmokeFailure, match="Drive download"):
        smoke.run(options)
    assert ("POST", "/deploy/start") not in client.calls
    assert not options.receipt_out.exists() and not client.running


def test_gpu_mismatch_prevents_drive_write(fixture):
    options, client, *_ = fixture
    options.download_missing = True
    client.passed_gate = False
    client.actual_name = "Different GPU"
    with pytest.raises(smoke.SmokeFailure, match="Actual GPU"):
        smoke.run(options)
    assert ("POST", "/models/model-a/resume-missing") not in client.calls
    assert not client.running
