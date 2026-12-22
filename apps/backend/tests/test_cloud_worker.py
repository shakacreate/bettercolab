"""Offline execution tests for the source payloads shipped to the Colab kernel."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bettercolab_backend.deployer import (
    MODELS, Deployer, GateError, _installer, _program, _verdict, build_install_script,
)
from bettercolab_backend.downloader import _check_url, download_weights
from bettercolab_backend.weight_verifier import verify_weights
from conftest import Recorder, fake_manifest


class Stream(io.BytesIO):
    def __init__(self, data, status=200, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


@pytest.fixture
def sample(tmp_path):
    data = b"manifest-weight"
    model = fake_manifest("sample", {"w.bin": data})
    variant = model["variants"][0]
    entry = variant["files"][0]
    entry["sha256"] = hashlib.sha256(data).hexdigest()
    path = tmp_path / entry["driveRelativePath"]
    path.parent.mkdir(parents=True)
    return model, variant, path, data


def test_hash_mismatch_and_stale_sidecar_cleanup(tmp_path, sample):
    model, variant, path, data = sample
    path.write_bytes(b"x" * len(data))
    assert verify_weights(tmp_path, model, variant)["files"][0]["status"] == "hash_mismatch"
    path.write_bytes(data)
    snapshot = path.stat()
    stale = Path(str(path) + ".tmp")
    stale.write_bytes(b"obsolete")
    assert not verify_weights(tmp_path, model, variant)["passed"]
    download_weights(tmp_path, model, variant, lambda _: None, lambda *_: pytest.fail("network"))
    assert not stale.exists() and snapshot.st_mtime_ns == path.stat().st_mtime_ns
    assert verify_weights(tmp_path, model, variant)["passed"]


def test_ignore_range_restarts_and_checks_digest(tmp_path, sample):
    model, variant, path, data = sample
    part = Path(str(path) + ".part")
    part.write_bytes(data[:4])
    progress = []

    def server(request, timeout):
        assert request.get_header("Range") == "bytes=4-"
        assert not path.exists()
        return Stream(data)

    download_weights(tmp_path, model, variant, progress.append, server)
    assert path.read_bytes() == data and not part.exists()
    assert progress[-1]["overallPercent"] == 100
    assert progress[-1]["filePercent"] == 100


@pytest.mark.parametrize("fault", ["short", "long", "bad-digest", "wrong-range", "bad-length"])
def test_faulty_http_does_not_publish_final(fault, tmp_path, sample):
    model, variant, path, data = sample
    if fault == "wrong-range":
        Path(str(path) + ".part").write_bytes(b"m")
    stream = {
        "short": Stream(data[:-1]),
        "long": Stream(data + b"x"),
        "bad-digest": Stream(b"x" * len(data)),
        "wrong-range": Stream(data, status=206, headers={"Content-Range": "bytes 0-14/15"}),
        "bad-length": Stream(data, headers={"Content-Length": "14"}),
    }[fault]
    with pytest.raises(ValueError):
        download_weights(tmp_path, model, variant, lambda _: None, lambda *a, **k: stream)
    assert not path.exists()
    assert not verify_weights(tmp_path, model, variant)["passed"]


@pytest.mark.parametrize("unsafe", ["http://example.org/", "https://127.0.0.1/",
                                    "https://169.254.169.254/", "https://[::1]/"])
def test_reject_local_or_cleartext_destinations(unsafe):
    with pytest.raises(ValueError):
        _check_url(unsafe)


def test_manifest_validation_does_not_follow_links(tmp_path, sample):
    model, variant, path, data = sample
    outside = tmp_path / "unrelated"
    outside.write_bytes(data)
    try:
        path.symlink_to(outside)
    except OSError as exc:
        # 未授予文件符号链接权限的 Windows 仍须验证真实的 NTFS 重解析路径。
        if getattr(exc, "winerror", None) != 1314 or not hasattr(Path, "is_junction"):
            raise
        redirected = tmp_path / "redirected"
        redirected.mkdir()
        outside = redirected / path.name
        outside.write_bytes(data)
        path.parent.rmdir()
        import _winapi
        _winapi.CreateJunction(str(redirected), str(path.parent))
        assert path.parent.is_junction() and path.read_bytes() == data
    with pytest.raises(ValueError):
        verify_weights(tmp_path, model, variant)
    with pytest.raises(ValueError):
        download_weights(tmp_path, model, variant, pytest.fail)
    assert outside.read_bytes() == data


def test_invalid_pins_refused(sample):
    model, variant, _, _ = sample
    env = model["pinnedEnv"]
    for key, value in (("engineCommit", "main"), ("pythonPackages", ["torch>=2.0"]),
                       ("pythonPackages", ["torch==2.*"]), ("repoUrl", "file:///tmp/any")):
        original = env[key]
        env[key] = value
        with pytest.raises(ValueError):
            build_install_script(model, variant)
        env[key] = original


def test_compiled_install_script_syntax(sample):
    model, variant, _, _ = sample
    script = build_install_script(model, variant)
    compile(_installer(script), "install", "exec")
    if shutil.which("bash") and os.name == "posix":
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)


def test_remote_payload_runs_and_refuses_unmounted_drive(tmp_path, sample, monkeypatch):
    """Use actual generated remote Python, no Google connection or HTTP requests."""
    model, variant, path, data = sample
    path.write_bytes(data)
    part = Path(str(path) + ".part")
    part.write_bytes(b"old tail")
    mount = tmp_path.as_posix()
    # Substitute the root of the temporary drive in the already generated worker.
    code = _program("download", MODELS, model, variant).replace(MODELS, mount)
    monkeypatch.setattr(os.path, "ismount", lambda p: False)
    with pytest.raises(RuntimeError):
        exec(code, {})
    assert part.exists()
    monkeypatch.setattr(os.path, "ismount", lambda p: p == "/content/drive")
    original = os.path.isdir
    monkeypatch.setattr(os.path, "isdir", lambda p: p == "/content/drive/MyDrive" or original(p))
    exec(code, {})
    assert path.read_bytes() == data and not part.exists()
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        exec(_program("verify", MODELS, model, variant).replace(MODELS, mount), {})
    result = _verdict(output.getvalue().replace(mount, MODELS), model, variant, MODELS)
    assert result["passed"]
    result["files"][0]["actualBytes"] -= 1
    with pytest.raises(RuntimeError):
        _verdict(json.dumps(result), model, variant, MODELS)


def test_failed_http_still_verifies_and_blocks_install(tmp_path, sample):
    model, variant, _, _ = sample
    calls = []
    hub = Recorder()

    async def run(source, **kwargs):
        kind = source.splitlines()[0].split(":")[1]
        calls.append(kind)
        if kind == "download":
            raise OSError("remote transfer interrupted")
        assert kind == "verify"
        return json.dumps(verify_weights(tmp_path, model, variant)).replace(tmp_path.as_posix(), MODELS)

    async def scenario():
        dep = Deployer(SimpleNamespace(provider=SimpleNamespace(run=run)), hub)
        result = await dep.download(model, variant)
        assert not result["passed"] and dep.phase == "BLOCKED"
        assert hub.events[-1] == ("verify.result", result)
        with pytest.raises(GateError):
            await dep.install(model, variant)
        assert calls == ["verify", "download", "verify", "verify"]

    asyncio.run(scenario())


def test_nonregular_temp_blocks_without_deletion(sample, tmp_path):
    model, variant, path, data = sample
    path.write_bytes(data)
    sibling = Path(str(path) + ".aria2")
    sibling.mkdir()
    check = verify_weights(tmp_path, model, variant)
    assert not check["passed"] and check["files"][0]["status"] == "partial_residual"
    with pytest.raises(ValueError):
        download_weights(tmp_path, model, variant, pytest.fail)
    assert sibling.is_dir() and path.read_bytes() == data


def test_dns_rebinding_cannot_connect_to_metadata(monkeypatch):
    import socket
    from bettercolab_backend.downloader import _open
    from urllib.request import Request

    resolves = iter(["8.8.8.8", "169.254.169.254"])
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", (next(resolves), 443))])
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("unexpected connection"))
    with pytest.raises(ValueError):
        _open(Request("https://files.example.invalid/weights"), timeout=1)


def test_full_download_uses_streaming_sha256_and_206_resume_reads_back(tmp_path, sample, monkeypatch):
    from bettercolab_backend import downloader as dl_mod

    model, variant, path, data = sample
    readback_calls = []
    real_digest_matches = dl_mod._digest_matches

    def spy_digest(p, spec):
        readback_calls.append(p.name)
        return real_digest_matches(p, spec)

    monkeypatch.setattr(dl_mod, "_digest_matches", spy_digest)

    # 1. 全量从零下载：流式 SHA256 校验通过，不触发写后全盘回读
    download_weights(tmp_path, model, variant, lambda _: None, lambda *a, **k: Stream(data))
    assert path.read_bytes() == data
    assert readback_calls == []

    # 2. 摘要不匹配时仍拒绝提交且保留安全清理
    path.unlink()
    with pytest.raises(ValueError, match="digest"):
        download_weights(tmp_path, model, variant, lambda _: None, lambda *a, **k: Stream(b"y" * len(data)))
    assert not path.exists()

    # 3. 断点续传 HTTP 206：必须回读全文件校验摘要
    part = Path(str(path) + ".part")
    part.write_bytes(data[:4])
    headers_206 = {"Content-Range": f"bytes 4-{len(data) - 1}/{len(data)}", "Content-Length": str(len(data) - 4)}
    download_weights(
        tmp_path, model, variant, lambda _: None,
        lambda *a, **k: Stream(data[4:], status=206, headers=headers_206),
    )
    assert path.read_bytes() == data
    assert readback_calls == [part.name]
