"""Faults at the boundaries between client, VM, Drive and the local gallery."""
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from bettercolab_backend import delivery, output_worker, recovery
from bettercolab_backend.config import ConfigStore, probe_dir
from bettercolab_backend.deployer import FAST_ROOT
from bettercolab_backend.gallery_manager import Artifact, GalleryManager
from bettercolab_backend.inference_engine import (JobManager, NativePythonAdapter,
    RemoteJobFailed, _forward_with_backoff)
from bettercolab_backend.models import GenerationJob
from bettercolab_backend.recipe_manager import RecipeManager
from bettercolab_backend.service import BetterColabService
from bettercolab_backend.ssh_transport import ForwardRateLimited
from bettercolab_backend.ws_hub import EventHub
from test_queue_v12 import queued


def fixture_job():
    return GenerationJob(id=uuid4().hex, modelId="minimax-h3", variantId="int8",
                         taskId="t2v", outputType="video", params={"seed":1},
                         createdAt="now", progress=5, status="running")


def test_vm_survives_client_exit_and_gallery_restart(tmp_path):
    job = fixture_job()
    drive, out = tmp_path / "drive", tmp_path / "out"
    out.mkdir()
    drive.mkdir()
    cfg = dict(root=str(out), job=job.id, account="account", model=job.modelId,
               native=False, extensions=[".mp4"])
    compile(delivery.launch(cfg), "<arm>", "exec")
    # Independent VM interpreter. Client submits one prompt marker then exits.
    vm = """
from bettercolab_backend import output_worker as w
from pathlib import Path
import json,sys
cfg=json.loads(sys.argv[1])
root=Path(cfg['root'])
w.mounted=lambda drive:drive.is_dir()
def get(path):
    if path=='/queue':
        queue=json.loads((root/'queue').read_text()) if (root/'queue').exists() else []
        return {'queue_running':queue,'queue_pending':[]}
    if not (root/'done').exists():return {}
    return {'abc':{'status':{'completed':True},'outputs':{'1':{'videos':[{'filename':'movie.mp4'}]}}}}
w.observe(cfg,get,Path(sys.argv[2]))
"""
    child = subprocess.Popen([sys.executable, "-B", "-c", vm, json.dumps(cfg), str(drive)])
    try:
        local = out / ("bc-" + job.id + ".json")
        for _ in range(150):
            if local.exists():
                break
            time.sleep(.05)
        assert local.is_file()
        submit = "from pathlib import Path;import sys;Path(sys.argv[1]).open('x').write(sys.argv[2])"
        subprocess.run([sys.executable, "-c", submit, str(out/"queue"),
                        json.dumps([[1, "abc", {}, {"client_id":job.id}]])], check=True)
        data = b"movie" * 450000
        (out/"movie.mp4").write_bytes(data)
        (out/"done").touch()
        assert child.wait(14) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    row = json.loads(local.read_bytes())
    folder = drive / "MyDrive/BetterColab/outputs/minimax-h3"
    saved = folder / ("BC_" + job.id + ".mp4")
    assert saved.read_bytes() == data
    assert row == json.loads((folder/(job.id+".json")).read_bytes())
    assert row["ticket"] == "abc" and row["sha256"] == hashlib.sha256(data).hexdigest()
    assert row["size"] == len(data) and row["state"] == "saved"
    # Client comes back only after verification of the on-disk VM receipt.
    row["path"] = "/content/drive/" + saved.relative_to(drive).as_posix()
    for account, ticket in (("other","abc"), ("account","wrong")):
        with pytest.raises(ValueError):
            delivery.validate(row, job, account, ticket)
    delivery.validate(row, job, "account", "abc")
    local_root = tmp_path / "中文作品"
    async def download(artifact, target):
        target.write_bytes(saved.read_bytes())
    engine = SimpleNamespace(download=download, backup=AsyncMock())
    manifest = dict(name="MiniMax H3", recipeVersion="1")
    artifact = Artifact("movie.mp4", "/output/movie.mp4")
    def save():
        asyncio.run(GalleryManager().save(engine, artifact, job, manifest, local_root, False, EventHub()))
    saved.write_bytes(b"partial")
    with pytest.raises(RuntimeError, match="SHA-256"):
        save()
    assert not GalleryManager().list_items(local_root)
    saved.write_bytes(data)
    save()
    engine.backup.assert_not_awaited()
    item, = GalleryManager().list_items(local_root)
    assert item.id == job.id and Path(item.localPath).read_bytes() == data
    assert item.driveBackupPath == row["path"]
    with pytest.raises(FileExistsError):
        save()


@pytest.mark.parametrize("fault", ["unmounted","collision","full","partial","ok"])
def test_cloud_storage_faults(tmp_path, monkeypatch, fault):
    job = fixture_job()
    src = tmp_path / "a.mp4"
    src.write_bytes(b"sample")
    row = dict(job=job.id, model=job.modelId, account="a", state="saving",
               size=6, sha256=output_worker.digest(src), ticket="id")
    folder = tmp_path/"MyDrive/BetterColab/outputs"/job.modelId
    target = folder/("BC_"+job.id+".mp4")
    monkeypatch.setattr(output_worker,"mounted",lambda d:fault!="unmounted")
    if fault == "collision":
        folder.mkdir(parents=True)
        target.write_bytes(b"existing")
    if fault == "full":
        def full(fd):
            raise OSError(28,"full")
        monkeypatch.setattr(output_worker.os,"fsync",full)
    if fault == "partial":
        row["size"] += 1
    if fault == "ok":
        first = output_worker.save(src,tmp_path,row)
        assert first == output_worker.save(src,tmp_path,row)
        assert len(list(folder.glob("*.mp4"))) == 1
    else:
        with pytest.raises(OSError):
            output_worker.save(src,tmp_path,row)
        assert not list(folder.glob("*.json"))
        if fault == "collision":
            assert target.read_bytes() == b"existing"
        else:
            assert not target.exists()


def test_two_429s_same_assignment(monkeypatch):
    sleeps = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleeps)
    provider = SimpleNamespace(forward=AsyncMock(side_effect=[
        ForwardRateLimited(63), ForwardRateLimited(74), 20301]),connect=AsyncMock())
    assert asyncio.run(_forward_with_backoff(SimpleNamespace(provider=provider),resume_read=True)) == 20301
    assert [a.args[0] for a in sleeps.await_args_list] == [63,74]
    provider.connect.assert_not_called()


@pytest.mark.parametrize("fault", ["false_live","kernel_timeout","failed","changed","busy"])
def test_repair_only_reads(monkeypatch, fault):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    provider = SimpleNamespace(forward_alive=lambda port:True, connect=AsyncMock(), run=AsyncMock(
        return_value="BC_ALIVE 1\nBC_BUSY" if fault=="busy" else "BC_ALIVE 1\nBC_HTTP 200"))
    if fault=="kernel_timeout":
        provider.run.side_effect = TimeoutError()
    rt = SimpleNamespace(provider=provider,_generation=2)
    a = NativePythonAdapter(rt,None)
    a.pid = 1
    a._ticket["id"] = "video"
    a._post = AsyncMock()
    a._reopen_tunnel = AsyncMock()
    a._artifact = lambda *args: "result"
    if fault=="changed":
        rt._generation += 1
    status = {"status_str":"error"} if fault=="failed" else {"completed":True}
    failures = [httpx.ReadTimeout("slow")] * 7 if fault=="false_live" else [httpx.ReadError("reset")] * 2
    a._get = AsyncMock(side_effect=failures + [{"id":{"status":status,"outputs":{}}}])
    if fault in ("changed","failed"):
        with pytest.raises(RemoteJobFailed if fault=="failed" else RuntimeError):
            asyncio.run(a.wait_result("id",None))
        if fault=="changed":
            a._get.assert_not_called()
    else:
        assert asyncio.run(a.wait_result("id",None)) == "result"
        assert a._reopen_tunnel.await_count == int(fault != "busy")
    provider.connect.assert_not_called()
    a._post.assert_not_called()


def test_close_detaches_without_interrupt(queued):
    manager, engine, add = queued
    async def run():
        started = asyncio.Event()
        async def hold(*args):
            started.set()
            await asyncio.Event().wait()
        engine.wait_result = hold
        engine.cancel_job = AsyncMock()
        job = await add("once",count=2,autoDisconnect=True)
        await started.wait()
        await manager.close()
        assert manager.jobs[job.id].status == "unconfirmed"
        assert engine.seen == ["once"]
        engine.cancel_job.assert_not_called()
        engine.runtime.disconnect.assert_not_called()
    asyncio.run(run())


def test_hf_isolated_from_drive_retry_and_switch(tmp_path,models):
    model = models[0][0]
    target = (model["id"],model["variants"][0]["id"])
    rt = SimpleNamespace(status=AsyncMock(return_value={"state":"connected","vramTotalGb":40}),
                         connect=AsyncMock(),begin_activity=lambda:None,end_activity=lambda:None,
                         set_active=lambda *a:None,loaded_source="drive")
    engine = SimpleNamespace(current=target,port=41)
    async def unload():
        engine.current = None
    async def load(*_):
        assert rt.studio_storage == d.models_dir
        engine.current = target
    engine.unload_current,engine.load_model = AsyncMock(side_effect=unload),AsyncMock(side_effect=load)
    ok = {"passed":True,"modelId":target[0],"variantId":target[1]}
    d = SimpleNamespace(verify=AsyncMock(return_value=ok),install=AsyncMock(return_value=False),
                        download=AsyncMock(side_effect=[{"passed":False},ok,ok]))
    cfg = ConfigStore(tmp_path)
    svc = BetterColabService(rt,cfg,RecipeManager(manifests=[model]),EventHub(),deployer=d,engine=engine)
    async def check():
        with pytest.raises(RuntimeError,match="直拉|Hugging Face"):
            await svc.start(*target,source="hf")
        engine.unload_current.assert_not_called()
        assert d.models_dir == cfg.get().driveModelsRoot
        await svc.start(*target,source="hf")
        await svc.drain()
        assert rt.loaded_source=="hf" and not svc.cached_verifications(target[0])
        assert d.download.await_args.kwargs == {"resume":True,"broadcast":False}
        assert d.models_dir != FAST_ROOT and not d.cache_on_ssd
        await svc.switch(*target,source="hf")
        assert engine.load_model.await_count==1
        await svc.switch(*target)
        assert rt.loaded_source=="drive" and engine.load_model.await_count==2
        rt.connect.assert_not_called()
    asyncio.run(check())


def test_operational_preflight_long_path(tmp_path, models):
    folder = tmp_path / ("项目"*45) / ("成品"*40) / ("目录"*20)
    assert probe_dir(folder) is None
    assert GalleryManager().probe(folder)["path"]
    from test_jobs import _submit
    _, job, gallery, _ = _submit(models, folder, False)
    gallery.change(folder/"exports", [job.id], "archive")
    blocked = tmp_path/"blocked"
    blocked.write_bytes(b"keep")
    assert "创建目录" in probe_dir(blocked)
    assert blocked.read_bytes()==b"keep"

@pytest.mark.parametrize("case", ["lost_ack","no_backup","preflight_denied","bad_host","engine_error"])
def test_managed_job_single_post(tmp_path, models, monkeypatch, case):
    from bettercolab_backend.inference_engine import InferenceEngine, ComfyUIAdapter
    from bettercolab_backend import config
    state = tmp_path / "state"
    folder = state / "ssh"
    folder.mkdir(parents=True)
    name = "bettercolab-original-0123456789abcdef.known_hosts"
    host = folder / name
    host.write_text(("other" if case == "bad_host" else "bettercolab-original") +
                    " ecdsa-sha2-nistp256 fixture")
    auth = SimpleNamespace(_tokens={"subject":"fixture","bound":True})
    provider = SimpleNamespace(auth=auth, state_dir=tmp_path, _owned_endpoint="original",
                               _known_identity=("bettercolab-original",host),
                               _current=lambda:SimpleNamespace(endpoint="original"),
                               connect=AsyncMock(), run=AsyncMock(return_value="BC_ARMED"))
    monkeypatch.setattr(config,"work_dirs",lambda root:iter([state,root]))
    model = models[0][0]
    variant = model["variants"][0]
    runtime = SimpleNamespace(provider=provider,begin_activity=lambda:None,end_activity=lambda:None,
                              disconnect=AsyncMock())
    engine = InferenceEngine(runtime,ConfigStore(tmp_path))
    adapter = engine._adapter = ComfyUIAdapter(runtime,engine.config)
    adapter.output = "/output"
    adapter.manifest = model
    engine.current = model["id"],variant["id"]
    adapter.build_request = AsyncMock(side_effect=lambda *a:{"client_id":adapter.client_id,"prompt":{}})
    adapter._watch = AsyncMock()
    adapter._artifact = lambda *_:Artifact("a.png","/output/a.png")
    manager = JobManager(engine,GalleryManager(tmp_path,auth),EventHub())
    root = tmp_path / "local"
    active = state/"active-comfy.json"
    backup = case != "no_backup"
    if case == "preflight_denied":
        monkeypatch.setattr(recovery,"remember",lambda *a: (_ for _ in ()).throw(PermissionError(13,"fixture")))
    def post(path,data):
        from uuid import UUID
        assert path=="/prompt" and str(UUID(hex=data["client_id"])) == data["prompt_id"]
        assert provider.run.await_count==int(backup)
        assert json.loads(active.read_bytes())["job"]["id"]==data["client_id"]
        if case=="lost_ack":
            raise httpx.ReadError("ack")
        return httpx.Response(200,json={"prompt_id":"remote"})
    adapter._post = AsyncMock(side_effect=post)
    def handler(req):
        if req.url.path == "/history/remote":
            return httpx.Response(200,json={"remote":{"status":{"completed":True,
                "status_str":"error" if case=="engine_error" else "success"},"outputs":{}}})
        if req.url.params["filename"]=="a.png":
            return httpx.Response(200,content=b"image")
        key = adapter.client_id
        return httpx.Response(200,json={"account":recovery._account(auth),"model":model["id"],
             "job":key,"ticket":"remote","state":"saved","size":5,
             "path":f"/content/drive/MyDrive/BetterColab/outputs/{model['id']}/BC_{key}.png",
             "sha256":hashlib.sha256(b"image").hexdigest()})
    async def run():
        async with httpx.AsyncClient(base_url="http://localhost",transport=httpx.MockTransport(handler)) as client:
            adapter.http = client
            j = await manager.submit(model,variant,"t2i",{"prompt":"fixture"},
                                     {"localOutputDir":str(root),"backupToDrive":backup})
            await manager.drain()
            actual = manager.jobs[j.id]
            rejected = case in ("bad_host","preflight_denied")
            assert adapter._post.await_count == int(not rejected)
            assert actual.status == ("failed" if rejected or case=="engine_error" else "completed"),actual
            assert not active.exists()
            if actual.status=="completed":
                assert actual.remoteId=="remote" and bool(actual.driveBackupPath)==backup
                assert len(manager.gallery.list_items(root))==1
            if case=="no_backup":
                provider.run.assert_not_called()
            provider.connect.assert_not_called()
            runtime.disconnect.assert_not_called()
    asyncio.run(run())


def test_config_fallback_restart(tmp_path,monkeypatch):
    from bettercolab_backend import config
    from bettercolab_backend.models import AppConfigPatch
    default = tmp_path/"legacy"
    fallback = tmp_path/"appdata"
    before = ConfigStore(default)
    before.patch(AppConfigPatch(backupToDrive=False))
    old = before.path.read_bytes()
    create = config.exclusive_temp
    def denied(path,*args):
        if path==default:
            raise PermissionError(13,"denied")
        return create(path,*args)
    monkeypatch.setattr(config,"exclusive_temp",denied)
    monkeypatch.setattr(config,"work_dirs",lambda state:iter([fallback,state]))
    before.patch(AppConfigPatch(backupToDrive=True))
    assert ConfigStore(default).get().backupToDrive
    assert (default/"config.json").read_bytes()==old


def test_total_bound_without_progress():
    a=NativePythonAdapter(SimpleNamespace(provider=SimpleNamespace()),None)
    a.TOTAL_SECONDS=.02
    a._ticket["id"]="image"
    a._get=AsyncMock(return_value={})
    with pytest.raises(TimeoutError,match="总时限"):
        asyncio.run(a.wait_result("id",None))
    a._get.assert_awaited_once()
