"""Synthetic cache/Drive trees. No credentials, cloud allocations or user files."""
import ast
import asyncio
import hashlib
import json
import os
import subprocess
import sys

import pytest

from bettercolab_backend.cleanup import cleanup_weights
from bettercolab_backend.deployer import _program
from bettercolab_backend.mirror import mirror_verified
from bettercolab_backend.models import AppConfigPatch
from test_api_contract import validate_response
from test_deployer_gate import system, _drain


U = "/api/v1/models/{modelId}/uninstall"
M = "/api/v1/config/maintenance"


def _post(client, scope, only=False):
    response = client.post(U.format(modelId="model-b"), json={
        "variantId": "fp16", "scope": scope, "cleanResidualsOnly": only})
    return validate_response(response, U, "post", 200)


def _remote_fixture(provider, drive, monkeypatch):
    # Execute the real stat/unlink program against our scratch mount, never the machine's Drive.
    original = provider.run
    async def run(source, **kwargs):
        if not source.startswith("# bettercolab:uninstall\n"):
            return await original(source, **kwargs)
        line = source.splitlines()[1]
        payload = ast.literal_eval(line.partition(" = ")[2])
        source = source.replace(line, "PAYLOAD = " + repr(dict(payload, folder=str(drive))), 1)
        prefix = ("import os\nbase=os.path.isdir\n"
                  "os.path.isdir=lambda p:p=='/content/drive/MyDrive' or base(p)\n"
                  "os.path.ismount=lambda p:p=='/content/drive'\n")
        result = subprocess.run([sys.executable, "-I", "-B", "-c", prefix+source], check=True,
                                text=True, capture_output=True, timeout=8)
        return result.stdout
    monkeypatch.setattr(provider, "run", run)


def test_both_stores_and_residual_recheck(system, monkeypatch):
    app, client, drive, provider = system
    _remote_fixture(provider, drive, monkeypatch)
    root = app.state.config.state_dir / "models"
    local = root / "model-b/fp16"
    remote = drive / "model-b/fp16"
    local.mkdir(parents=True)
    (local/"good.bin").write_bytes(b"good")
    (local/"good.bin.part").write_bytes(b"local")
    (remote/"good.bin.aria2").write_bytes(b"meta")
    keep = remote/"notes.tmp"
    keep.write_bytes(b"unlisted")
    with client.websocket_connect("ws://127.0.0.1:8765/ws/events") as ws:
        result = _post(client, "both", True).json()
        while (event := ws.receive_json())["type"] != "model.uninstalled":
            pass
    assert event["payload"] == {**result, "modelId":"model-b","variantId":"fp16","scope":"both","cleanResidualsOnly":True}
    assert (result["deletedFiles"], result["freedBytes"]) == (2,9)
    assert result["verifyReport"]["passed"] and (local/"good.bin").read_bytes() == b"good"
    result = _post(client, "drive").json()
    assert (result["deletedFiles"],result["freedBytes"]) == (2,9)
    assert not result["verifyReport"]["passed"] and (local/"good.bin").is_file()
    assert keep.is_file() and (drive/"model-a/fp16/good.bin").is_file()
    result = _post(client, "drive").json()
    assert (result["deletedFiles"], result["freedBytes"]) == (0,0)


def test_active_busy_and_client_paths_fail_closed(system):
    app, client, drive, _ = system
    before = (drive/"model-a/fp16/good.bin").read_bytes()
    response = client.post(U.format(modelId="model-a"), json={"variantId":"fp16","scope":"both"})
    assert response.status_code == 409 and "显存" in response.json()["detail"]
    for extra in ({"path":"/anything"}, {"scope":"other"}, {"cleanResidualsOnly":None}):
        assert client.post(U.format(modelId="model-b"),json={"variantId":"fp16","scope":"drive",**extra}).status_code == 422
    assert (drive/"model-a/fp16/good.bin").read_bytes() == before


def test_local_only_offline_and_protected_outputs(system):
    app, client, drive, _ = system
    cfg = app.state.config
    p = cfg.state_dir/"models/model-b/fp16/good.bin"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"good")
    cfg.patch(AppConfigPatch(localOutputDir=str(p.parent)))
    assert client.post(U.format(modelId="model-b"), json={"variantId":"fp16","scope":"local"}).status_code == 409
    assert p.read_bytes() == b"good"
    cfg.patch(AppConfigPatch(localOutputDir=str(cfg.state_dir/"elsewhere")))
    client.post("/api/v1/colab/disconnect")
    assert client.post(U.format(modelId="model-b"), json={"variantId":"fp16","scope":"both"}).status_code == 409
    assert _post(client, "local").json()["freedBytes"] == 4 and not p.exists()
    assert (drive/"model-b/fp16/good.bin").is_file()


def test_metadata_only_cache_and_reset(system):
    app, client, _, _ = system
    store = app.state.config
    out = store.get().localOutputDir
    from pathlib import Path
    path = Path(out)/"image.png"
    path.parent.mkdir()
    path.write_bytes(b"my-art")
    credential = store.state_dir/"google-oauth-client.json"
    credential.write_bytes(b"not a cache")
    tmp = store.state_dir/".config-12345678.tmp"
    tmp.write_bytes(b"tmp")
    stale_unknown = store.state_dir/"unowned.tmp"
    stale_unknown.touch()
    result = validate_response(client.post(M,json={"action":"clear_cache"}), M, "post",200).json()
    assert (result["deletedFiles"],result["freedBytes"])==(1,3)
    assert path.is_file() and credential.is_file() and stale_unknown.is_file() and not tmp.exists()
    store.patch(AppConfigPatch(backupToDrive=True, idleTimeoutMinutes=10))
    assert client.post(M,json={"action":"reset_config"}).status_code ==409
    client.post("/api/v1/colab/disconnect")
    cfg = validate_response(client.post(M,json={"action":"reset_config"}), M, "post",200).json()["config"]
    assert cfg["localOutputDir"]==out and cfg["idleTimeoutMinutes"]==30 and not cfg["backupToDrive"]
    assert json.loads(store.path.read_bytes())==cfg and path.read_bytes()==b"my-art" and credential.is_file()


def test_unlisted_and_unsafe_names_preflight_before_deleting(tmp_path, models):
    model=models[0][0];variant=model["variants"][0]
    root=tmp_path/"models"
    first=root/variant["files"][0]["driveRelativePath"]
    first.parent.mkdir(parents=True);first.write_bytes(b"valid")
    bad=root/variant["files"][1]["driveRelativePath"]
    elsewhere=tmp_path/"artwork";elsewhere.write_bytes(b"original")
    try:
        bad.symlink_to(elsewhere)
    except OSError as err:
        # Windows 未开启开发者模式/管理员权限时不允许创建符号链接，跳过该子断言并继续验证后续硬链接与路径校验
        if getattr(err, "winerror", None) != 1314:
            raise
    else:
        with pytest.raises(ValueError): cleanup_weights(root,model,variant)
        assert first.exists() and elsewhere.read_bytes()==b"original"
        bad.unlink()
    os.link(elsewhere,bad)
    with pytest.raises(ValueError): cleanup_weights(root,model,variant)
    assert first.exists() and elsewhere.read_bytes()==b"original"
    for unsafe in ("other/fp16/good.bin","model-a/fp16/../good.bin","model-a/fp16/NUL/good.bin","model-a/fp16/a:dir/good.bin"):
        row={**variant["files"][0],"driveRelativePath":unsafe}
        with pytest.raises(ValueError): cleanup_weights(root,model,{**variant,"files":[row]})
    alias=tmp_path/"alias"
    try:
        alias.symlink_to(root, target_is_directory=True)
    except OSError as err:
        if getattr(err, "winerror", None) != 1314:
            raise
    else:
        with pytest.raises(ValueError): cleanup_weights(alias,model,variant)
    for path in ("/content/drive/MyDrive","/content/drive/MyDrive/BetterColab/outputs"):
        with pytest.raises(ValueError): _program("uninstall",path,model,variant)


def test_streamed_mirror_resume_validation_and_noclobber(models,tmp_path):
    model, data = models[0][0],models[1]
    variant=model["variants"][0]
    for spec in variant["files"]:
        spec["sha256"]=hashlib.sha256(data[spec["filename"]]).hexdigest()
    root=tmp_path/"models";p=root/"model-a/fp16/good.bin";p.parent.mkdir(parents=True)
    (p.parent/"good.bin.part").write_bytes(b"go")
    class Stream:
        def __init__(self): self.offsets=[]
        async def stream_weight(self,remote,sink,offset,expected):
            key=remote.rsplit("/",1)[-1];self.offsets.append((key,offset))
            sink.write(data[key][offset:])
    s=Stream()
    def run(): asyncio.run(mirror_verified(s,root,tmp_path/"outputs","/content/drive/MyDrive/BetterColab/models",model,variant))
    run()
    assert s.offsets==[("good.bin",2),("target.bin",0)] and p.read_bytes()==b"good"
    run()
    assert len(s.offsets)==2
    (p.parent/"target.bin").unlink()
    data["target.bin"]=b"wrong"
    with pytest.raises(ValueError): run()
    assert not (p.parent/"target.bin").exists()


def test_download_backup_local_through_api(system,monkeypatch):
    app,client,_,provider=system
    blobs=provider.blobs
    async def stream(remote,sink,offset,expected):
        data=blobs[remote.rsplit("/",1)[1]]
        assert expected==len(data)
        sink.write(data[offset:])
    monkeypatch.setattr(provider, "stream_weight",stream,raising=False)
    r=client.post("/api/v1/models/model-b/download",json={"variantId":"fp16","backupLocal":True})
    assert r.status_code==202
    _drain(app,client)
    assert (app.state.config.state_dir/"models/model-b/fp16/good.bin").read_bytes()==b"good"
