"""Real API/orchestration/weight gate with a local stand-in for the SSH transport."""
from __future__ import annotations

import ast
import asyncio
import io
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

from bettercolab_backend.colab_runtime import RuntimeManager
from bettercolab_backend.config import ConfigStore
from bettercolab_backend.deployer import build_install_script
from bettercolab_backend.downloader import download_weights
from bettercolab_backend.main import create_app
from bettercolab_backend.models import AppConfigPatch
from bettercolab_backend.recipe_manager import RecipeManager
from bettercolab_backend.weight_verifier import verify_weights
from bettercolab_backend.ws_hub import EventHub
from conftest import CONTRACT_ROOT
from test_api_contract import validate_response
from test_idle_watchdog import RuntimeProvider


_DEPLOY = "/api/v1/deploy/start"
_SWITCH = "/api/v1/models/{modelId}/switch"
_VERIFY = "/api/v1/models/{modelId}/verify"
_VID = {"variantId": "fp16"}


class FakeAuth:
    ready = True

    async def status(self):
        return {"authenticated": True, "driveMounted": True}

    async def close(self):
        pass


class LocalProvider(RuntimeProvider):
    """Decode the real remote script envelope; never run shell/pip or contact any URL."""
    def __init__(self, blobs, mount):
        super().__init__()
        self.blobs = blobs
        self.mount = mount
        self.trace = []
        self.downloads = []
        self.planned = []

    async def run(self, command, *, timeout=None, on_line=None):
        kind = command.splitlines()[0].removeprefix("# bettercolab:")
        if kind == "install":
            self.trace.append(("install",))
            return ""
        assert kind in {"verify", "download"}, command
        row = next(x for x in command.splitlines() if x.startswith("PAYLOAD = "))
        payload = ast.literal_eval(row.split(" = ", 1)[1])
        remote_root = payload["folder"]
        assert remote_root == "/content/drive/MyDrive/BetterColab/models"
        root = self.mount
        manifest, variant = payload["manifest"], payload["variant"]
        self.trace.append((kind, manifest["id"]))
        if kind == "verify":
            # Execute the exact provider-generated verifier in a child process
            # with only the remote test mount changed, just as the kernel would.
            local_payload = dict(payload, folder=str(root))
            source = command.replace(row, "PAYLOAD = " + repr(local_payload), 1)
            source = ("import os\n"
                      "_original_ismount = os.path.ismount\n"
                      "_original_isdir = os.path.isdir\n"
                      "os.path.ismount = lambda p: p == '/content/drive' or _original_ismount(p)\n"
                      "os.path.isdir = lambda p: p == '/content/drive/MyDrive' or _original_isdir(p)\n"
                      + source)
            result = subprocess.run([sys.executable, "-I", "-B", "-c", source],
                                    capture_output=True, text=True, timeout=5, check=True)
            lines = result.stdout.strip().splitlines()
            report = json.loads(lines[-1])
            assert report == (verify_weights(root, manifest, variant) | {
                "checkedAt": report["checkedAt"]
            })
            for item in report["files"]:
                item["drivePath"] = remote_root + "/" + Path(item["drivePath"]).relative_to(root).as_posix()
            return json.dumps(report, ensure_ascii=False)
        self.planned.extend(file["filename"] for file in variant["files"])

        class Response(io.BytesIO):
            pass

        def fake_urlopen(request, timeout=None):
            filename = request.full_url.rsplit("/", 1)[-1]
            assert request.full_url.startswith("https://example.invalid/weights/")
            content = self.blobs[filename]
            header = request.get_header("Range")
            self.downloads.append((filename, header))
            if header:
                offset = int(re.fullmatch(r"bytes=(\d+)-", header)[1])
                response = Response(content[offset:])
                response.status = 206
                response.headers = {
                    "Content-Length": str(len(content) - offset),
                    "Content-Range": f"bytes {offset}-{len(content)-1}/{len(content)}",
                }
            else:
                response = Response(content)
                response.status = 200
                response.headers = {"Content-Length": str(len(content))}
            return response

        lines = []
        def progress(data):
            stdout = json.dumps(data)
            lines.append(stdout)
        download_weights(root, manifest, variant, progress, fake_urlopen,
                         complete=payload["complete"])
        if on_line is not None:
            for stdout in lines:
                notified = on_line(stdout)
                if asyncio.iscoroutine(notified):
                    await notified
        return "\n".join(lines)


class FakeEngine:
    def __init__(self, trace):
        self.log = trace
        self.current = ("model-a", "fp16")
        self.port = 18188

    async def unload_current(self):
        assert self.current is not None, "cannot release VRAM before a model is loaded"
        self.log.append(("unload", self.current[0]))
        self.current = None

    async def load_model(self, manifest, variant):
        assert self.current is None, "new model loaded before releasing VRAM"
        self.log.append(("load", manifest["id"]))
        self.current = (manifest["id"], variant["id"])

    async def aclose(self):
        pass


@pytest.fixture
def system(models, tmp_path):
    manifests, blobs = models
    drive = tmp_path / "mounted-models"
    for manifest in manifests:
        for file in manifest["variants"][0]["files"]:
            local = drive / file["driveRelativePath"]
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(blobs[file["filename"]])
    hub = EventHub(CONTRACT_ROOT)
    config = ConfigStore(tmp_path / "settings")
    config.patch(AppConfigPatch(localOutputDir=str(tmp_path / "outputs")))
    recipes = RecipeManager(contracts_root=CONTRACT_ROOT, manifests=manifests,
                            custom_dir=tmp_path / "custom")
    provider = LocalProvider(blobs, drive)
    runtime = RuntimeManager(provider, config, hub)
    app = create_app(state_dir=tmp_path, contracts_root=CONTRACT_ROOT,
                     auth=FakeAuth(), config=config, recipes=recipes, hub=hub,
                     runtime=runtime, engine=FakeEngine(provider.trace))
    with TestClient(app, base_url="http://localhost:8765") as client:
        assert client.post("/api/v1/colab/connect", json={"gpuTier": "T4"}).status_code == 200
        yield app, client, drive, provider


def _drain(app, client):
    async def drain():
        await asyncio.wait_for(app.state.service.drain(), 4)
    client.portal.call(drain)


def _blocked(client, model_id, code):
    response = validate_response(client.post(_DEPLOY, json={"modelId": model_id} | _VID),
                                 _DEPLOY, "post", 409)
    report = response.json()
    assert report["passed"] is False
    assert report["modelId"] == model_id
    item = next(record for record in report["files"] if record["filename"] == "target.bin")
    assert item["status"] == code
    stages = client.get("/api/v1/deploy/status").json()
    assert stages["overallStatus"] == "blocked"
    phase = {stage["id"]: stage["status"] for stage in stages["stages"]}
    assert (phase["verify"], phase["deploy"], phase["tunnel"]) == ("blocked", "pending", "pending")
    return item


def test_recipe_pins_commits(models):
    manifest = models[0][0]
    script = build_install_script(manifest, manifest["variants"][0])
    pin = manifest["pinnedEnv"]
    # Accept checkout preceded by git -C ... and options, but not fetch/clone
    # claiming a lock without ever checking it out.
    for commit in [pin["engineCommit"]] + [node["commit"] for node in pin["customNodes"]]:
        assert re.search(rf'(?m)\bgit\b[^\n]*\bcheckout\b[^\n]*{commit}\b', script)
    for package in pin["pythonPackages"]:
        assert package in script
    installs = [shlex.split(line.strip()) for line in script.splitlines()
                if re.search(r"\bpip(?:\s+--python=\S+)?\s+install\b", line)]
    assert installs
    assert all("-r" not in command and "--requirements" not in command for command in installs)
    for command in installs:
        names = [x for x in command[command.index("install") + 1:] if not x.startswith("-")]
        assert names and all("==" in x for x in names), command


def test_install_script_uses_without_pip_and_pip_python(models, tmp_path):
    """验证锁版本安装脚本在无 ensurepip 环境下改用 --without-pip 与 --python 选项。"""
    manifest = models[0][0]
    script = build_install_script(manifest, manifest["variants"][0])
    assert 'python3 -I -m venv --without-pip "$stage/venv"' in script
    assert 'python3 -I -m pip --python="$stage/venv/bin/python" install' in script
    assert 'python3 -I -m pip --python="$stage/venv/bin/python" check --isolated --disable-pip-version-check' in script

    venv_dir = tmp_path / "venv"
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(venv_dir)], check=True)
    venv_python = venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    check = subprocess.run(
        [sys.executable, "-I", "-m", "pip", f"--python={venv_python}", "check", "--isolated", "--disable-pip-version-check"],
        capture_output=True, text=True, check=False,
    )
    assert check.returncode == 0, check.stderr or check.stdout


def test_verify_blocks_missing_file(system):
    app, client, drive, provider = system
    (drive / "model-b/fp16/target.bin").unlink()
    with client.websocket_connect("ws://127.0.0.1:8765/ws/events") as socket:
        item = _blocked(client, "model-b", "missing")
        assert item["actualBytes"] == 0 < item["expectedBytes"]
        # Delimit the events from this synchronous request; a missing event
        # fails the assertion without waiting forever for a message.
        client.portal.call(app.state.hub.log, "INFO", "test", "verification request done")
        received = []
        while True:
            event = socket.receive_json()
            if event["type"] == "log.entry" and event["payload"]["source"] == "test":
                break
            received.append(event)
        verify = [event["payload"] for event in received if event["type"] == "verify.result"]
        assert len(verify) == 1
        assert verify[0]["passed"] is False and verify[0]["modelId"] == "model-b"
    assert provider.trace == [("verify", "model-b")]


def test_verify_blocks_one_byte_short(system):
    _, client, drive, provider = system
    # Force the actual state to change after a success, catching cached checks.
    initial = client.post(_VERIFY.format(modelId="model-b"), json=_VID)
    assert initial.json()["passed"] is True
    target = drive / "model-b/fp16/target.bin"
    target.write_bytes(target.read_bytes()[:-1])
    item = _blocked(client, "model-b", "size_mismatch")
    assert item["expectedBytes"] - item["actualBytes"] == 1
    assert provider.trace == [("verify", "model-b"), ("verify", "model-b")]


def test_verify_blocks_part_residual(system):
    _, client, drive, provider = system
    folder = drive / "model-b/fp16"
    for suffix in (".part", ".tmp", ".aria2"):
        tmp_file = folder / f"target.bin{suffix}"
        tmp_file.write_bytes(b"x")
        item = _blocked(client, "model-b", "partial_residual")
        assert item["expectedBytes"] == item["actualBytes"]
        tmp_file.unlink()
    assert provider.trace == [("verify", "model-b")] * 3


def test_resume_only_downloads_missing(system):
    app, client, drive, provider = system
    folder = drive / "model-b/fp16"
    (folder / "target.bin").unlink()
    (folder / "target.bin.part").write_bytes(b"r")
    untouched = folder / "good.bin"
    before = untouched.stat().st_mtime_ns
    response = client.post("/api/v1/models/model-b/resume-missing", json=_VID)
    assert response.status_code == 202, response.text
    _drain(app, client)
    assert provider.planned == ["target.bin"]
    assert provider.downloads == [("target.bin", "bytes=1-")]
    assert (folder / "target.bin").read_bytes() == b"right"
    assert not (folder / "target.bin.part").exists()
    assert untouched.read_bytes() == b"good" and untouched.stat().st_mtime_ns == before
    assert provider.trace == [("verify", "model-b"), ("download", "model-b"), ("verify", "model-b")]


def test_model_switch_unloads_vram_first(system):
    _, client, drive, provider = system
    target = drive / "model-b/fp16/target.bin"
    original = target.read_bytes()
    target.unlink()
    route = _SWITCH.format(modelId="model-b")
    gate = validate_response(client.post(route, json=_VID), _SWITCH, "post", 409)
    assert gate.json()["passed"] is False
    assert provider.trace == [("verify", "model-b")]

    target.write_bytes(original)
    response = client.post(route, json=_VID)
    assert response.status_code == 200, response.text
    assert provider.trace[-2:] == [("unload", "model-a"), ("load", "model-b")]
    assert ("verify", "model-b") in provider.trace[1:-2]
