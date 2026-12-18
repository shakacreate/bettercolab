"""Offline contract tests of the explicit recipe pin resolver."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import httpx
import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("bettercolab_recipe_pin_resolver_test", SCRIPTS / "recipe_pin_resolver.py")
rp = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = rp
spec.loader.exec_module(rp)
CATALOG = SCRIPTS.parents[2] / "shared/recipes/catalog.v1.json"


def test_resolver_uses_release_tag_and_peels_annotated_tag():
    seen = []
    annotated = "a" * 40
    commit = "b" * 40

    def mock(request):
        path = request.url.path
        seen.append(path)
        assert request.url.host == "api.github.com"
        if path.endswith("/releases/latest"):
            return httpx.Response(200, json={"tag_name": "v2.1", "target_commitish": "main",
                                             "draft": False, "prerelease": False})
        if path.endswith("/git/ref/tags/v2.1"):
            return httpx.Response(200, json={"object": {"type": "tag", "sha": annotated}})
        if path.endswith("/git/tags/" + annotated):
            return httpx.Response(200, json={"object": {"type": "commit", "sha": commit}})
        assert path.endswith("/commits/" + commit)
        return httpx.Response(200, json={"sha": commit})

    with httpx.Client(transport=httpx.MockTransport(mock)) as http:
        resolver = rp.Resolver(http)
        assert resolver.git_pin("https://github.com/owner/repo", None) == commit
        assert resolver.git_pin("https://github.com/owner/repo", None) == commit
    assert len(seen) == 4 and not any("main" in x for x in seen)


def test_pin_resolver_hf_redirect_strips_auth_and_pins_exact_lfs_size():
    commit, lfs_sha, size = "c" * 40, "d" * 64, 24_950_184_416
    seen = []

    def mock(request):
        assert request.method == "HEAD"
        assert request.headers["accept-encoding"] == "identity"
        seen.append(request)
        if request.url.host == "huggingface.co":
            assert request.headers["authorization"] == "Bearer hf_stub"
            return httpx.Response(302, headers={
                "location": "https://cas-bridge.xethub.hf.co/object?X-Amz-Signature=ephemeral",
                "content-length": "123", "x-linked-size": str(size),
                "x-linked-etag": f'"{lfs_sha}"', "x-repo-commit": commit,
            })
        assert request.url.host == "cas-bridge.xethub.hf.co"
        assert "authorization" not in request.headers
        return httpx.Response(200, headers={"content-length": str(size), "etag": '"cdn-etag"'})

    with httpx.Client(transport=httpx.MockTransport(mock)) as http:
        pin = rp.Resolver(http, hf_token="hf_stub").weight_pin(
            "https://huggingface.co/pub/weights/resolve/main/large.safetensors", what="model/variant/weight",
        )
    assert (pin.size, pin.sha256) == (size, lfs_sha)
    assert pin.url == f"https://huggingface.co/pub/weights/resolve/{commit}/large.safetensors"
    assert len(seen) == 4
    assert "ephemeral" not in pin.url


def test_pin_resolver_ignores_direct_git_and_cdn_etags():
    rev = "f" * 40

    def mock(request):
        return httpx.Response(200, headers={"content-length": "731", "x-repo-commit": rev,
                                            "etag": '"' + "b" * 40 + '"', "content-type": "application/json"})

    with httpx.Client(transport=httpx.MockTransport(mock)) as http:
        pin = rp.Resolver(http).weight_pin(f"https://huggingface.co/pub/repo/resolve/{rev}/config.json", what="config")
    assert pin.size == 731 and pin.sha256 is None


def test_pin_resolver_blocks_redirect_and_rate_limit():
    def blocked(request):
        if request.url.host == "api.github.com":
            return httpx.Response(429, headers={"retry-after": "30"})
        assert request.url.host == "huggingface.co"
        return httpx.Response(302, headers={"location": "https://127.0.0.1/sensitive"})
    with httpx.Client(transport=httpx.MockTransport(blocked)) as http:
        resolver = rp.Resolver(http, hf_token="do-not-disclose")
        with pytest.raises(rp.PinError, match="rate limit.*Retry-After 30"):
            resolver.git_pin("https://github.com/owner/repo", None)
        with pytest.raises(rp.PinError, match="outside"):
            resolver.weight_pin("https://huggingface.co/pub/repo/resolve/main/config.json", what="config")


def test_pin_resolver_blocks_no_stable_release_and_wrong_backing_length():
    def mock(request):
        if request.url.host == "api.github.com":
            assert request.url.path.endswith("/releases/latest")
            return httpx.Response(404)
        if request.url.host == "huggingface.co":
            return httpx.Response(302, headers={"location": "https://cdn-lfs.hf.co/blob",
                                                "x-linked-size": "12", "x-repo-commit": "a" * 40})
        return httpx.Response(200, headers={"content-length": "11"})
    with httpx.Client(transport=httpx.MockTransport(mock)) as http:
        resolver = rp.Resolver(http)
        with pytest.raises(rp.PinError, match="no latest stable release.*404"):
            resolver.git_pin("https://github.com/owner/repo", None)
        with pytest.raises(rp.PinError, match="disagrees"):
            resolver.weight_pin("https://huggingface.co/pub/repo/resolve/main/config.json", what="config")


def test_pin_resolver_default_is_offline_and_will_not_overwrite(monkeypatch, tmp_path, capsys):
    def no_network(*args, **kwargs):
        raise AssertionError("offline plan must not instantiate a network client")

    monkeypatch.setattr(rp.httpx, "Client", no_network)
    before = CATALOG.read_bytes()
    assert rp.main(["--model", "minimax-h3"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "offline-plan" and [m["id"] for m in result["models"]] == ["minimax-h3"]
    target = tmp_path / "candidate.json"
    assert rp.main(["--output", str(target)]) == 1
    assert not target.exists()
    target.write_text("do not overwrite")
    with pytest.raises(rp.PinError, match="overwrite"):
        rp._write_new(target, "replacement")
    assert target.read_text() == "do not overwrite" and CATALOG.read_bytes() == before


def test_pin_resolver_receipt_requires_exact_artifact_and_vram(tmp_path):
    model = deepcopy(json.loads(CATALOG.read_bytes())["models"][0])
    env = model["pinnedEnv"]
    env["engineCommit"] = "a" * 40
    for node in env["customNodes"]:
        node["commit"] = "b" * 40
    for variant in model["variants"]:
        for file in variant["files"]:
            file["downloadUrl"] = file["downloadUrl"].replace("/main/", "/" + "c" * 40 + "/")
        variant["totalSizeBytes"] = sum(file["sizeBytes"] for file in variant["files"])
    model["recipeStatus"] = "template_needs_pin"
    artifact = tmp_path / "clip.mp4"
    artifact.write_bytes(b"native-artifact-test")
    receipt = {
        "version": 1, "live": True, "status": "completed",
        "modelId": model["id"], "variantId": model["variants"][0]["id"],
        "taskId": model["tasks"][0]["id"], "jobId": "job123",
        "gpuTier": "A100_40G", "gpuName": "NVIDIA A100-SXM4-40GB", "vramTotalGb": 40,
        "manifestSha256": rp.manifest_sha256(model), "catalogSha256": "a" * 64,
        "timestamp": "2026-12-17T18:18:22Z", "artifactPath": str(artifact),
        "artifactBytes": artifact.stat().st_size, "artifactSha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
    }
    assert "A100_40G" in rp.check_receipt(receipt, model, "a" * 64)
    with pytest.raises(rp.PinError, match="exact staged"):
        rp.check_receipt(receipt, model, "b" * 64)
    assert "G4" in rp.check_receipt({**receipt, "gpuTier": "G4", "gpuName": "NVIDIA RTX PRO 6000",
                                     "vramTotalGb": 96}, model, "a" * 64)
    with pytest.raises(rp.PinError, match="observed GPU"):
        rp.check_receipt({**receipt, "gpuTier": "T4", "gpuName": "NVIDIA T4",
                          "vramTotalGb": 8}, model, "a" * 64)
    artifact.write_bytes(b"fabricated-artifact!")
    with pytest.raises(rp.PinError, match="recorded SHA-256"):
        rp.check_receipt(receipt, model, "a" * 64)
