"""Export failover, retry and private browser sessions. Never allocates a GPU."""
import asyncio
import base64
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import pytest
from bettercolab_backend import panels, cloud_worker, deployer, engine_remote
from bettercolab_backend.config import display_path, io_path
from bettercolab_backend.gallery_manager import GalleryManager, Artifact, DriveDownload
from bettercolab_backend.models import GenerationJob
from bettercolab_backend.service import BetterColabService, MaintenanceConflict
from bettercolab_backend.colab_runtime import RuntimeManager
from test_jobs import EngineTransport
from conftest import Recorder, CONTRACT_ROOT


def setup(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    primary = tmp_path / "default"
    fallback = tmp_path / "spare"
    (state/"fallback-output.txt").write_text(str(fallback),encoding="utf8")
    auth=SimpleNamespace(_tokens={"bound":True,"email":"test@example.org"})
    g=GalleryManager(state,auth)
    job=GenerationJob(id="a"*32,modelId="mock",variantId="fp16",taskId="t2v",outputType="video",
                      status="downloading_result",progress=95,createdAt="2026-01-01T00:00:00Z",params={})
    return g,job,primary,fallback,EngineTransport(),Artifact("video.mp4","/content/engine/output/video.mp4")


def deny(monkeypatch,roots):
    original=Path.mkdir
    def key(path):
        # GalleryManager uses io_path()/resolve(); mirror both sides of the denial
        # comparison so Windows extended-length roots still match on CI.
        return os.path.normcase(display_path(io_path(path).resolve()))
    blocked={key(root) for root in roots}
    def create(path,*args,**kwargs):
        if path.name.startswith(".bc-export-") and key(path.parent) in blocked:
            raise PermissionError(13,"test")
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,"mkdir",create)


def test_drive_precedes_local_and_fallback_is_indexed(tmp_path,monkeypatch):
    g,j,p,f,e,a=setup(tmp_path)
    deny(monkeypatch,[p])
    assert g.probe(p)["path"]==str(f)
    item=asyncio.run(g.save(e,a,j,{"name":"Test","recipeVersion":"1"},p,True,Recorder()))
    assert [x[0] for x in e.calls]==["backup","download"]
    assert item.driveBackedUp and Path(item.localPath).parent==f
    assert g.list_items(p)[0].localPath==item.localPath and not g.pending
    assert g.change(p,[j.id],"favorite")[0].favorite


def test_drive_failure_preserves_local(tmp_path):
    g,j,p,f,e,a=setup(tmp_path)
    e.backup=AsyncMock(side_effect=RuntimeError("drive full"))
    item=asyncio.run(g.save(e,a,j,{"name":"Test","recipeVersion":"1"},p,True,Recorder()))
    assert not item.driveBackedUp and Path(item.localPath).is_file()


def test_restart_retry_never_resubmits(tmp_path,monkeypatch):
    g,j,p,f,e,a=setup(tmp_path)
    manifest={"name":"Test","recipeVersion":"1"}
    with monkeypatch.context() as m:
        deny(m,[p,f])
        with pytest.raises(PermissionError):
            asyncio.run(g.save(e,a,j,manifest,p,True,Recorder()))
    assert [x[0] for x in e.calls]==["backup"]
    new=GalleryManager(g.state,g.auth)
    new.auth._tokens["email"]="another@example.org"
    new.restore(p)
    assert not new.pending
    new.auth._tokens["email"]="test@example.org"
    new.restore(p)
    assert j.id in new.pending
    data=b"media"
    provider=SimpleNamespace(run=AsyncMock(side_effect=[
        "BC_DATA "+base64.b64encode(data).decode(), "BC_END "+hashlib.sha256(data).hexdigest()]))
    runtime=SimpleNamespace(provider=provider,status=AsyncMock(return_value={"state":"connected"}),
                            begin_activity=lambda:None,end_activity=lambda:None)
    service=BetterColabService(runtime,SimpleNamespace(get=lambda:{"localOutputDir":str(p),"driveModelsRoot":"test"}),
        SimpleNamespace(variant=lambda *args:(manifest,{})),Recorder(),auth=new.auth,gallery=new,engine=e)
    result=asyncio.run(service.redownload(j.id))
    assert Path(result["localPath"]).read_bytes()==data
    assert len(e.calls)==1 and provider.run.await_count==2
    assert not new.pending and not list(p.glob("bettercolab_pending/*.json"))


def test_unsafe_receipt_never_read(tmp_path):
    g,j,p,*_=setup(tmp_path)
    j.driveBackupPath="/content/drive/MyDrive/other/file.mp4"
    g.remember(p,j,None,None)
    g.pending.clear()
    g.restore(p)
    assert not g.pending


def test_reject_truncated_drive_retry(tmp_path):
    provider=SimpleNamespace(run=AsyncMock(side_effect=["BC_DATA eA==","BC_END wrong"]))
    with pytest.raises(RuntimeError):
        asyncio.run(DriveDownload(provider,"test").download(None,tmp_path/"test.part"))


def test_native_idle_activity():
    runtime=SimpleNamespace(panel_busy=AsyncMock(return_value=True),touch=lambda: setattr(runtime,"touched",True))
    asyncio.run(RuntimeManager._watch_panel(runtime))
    assert runtime.touched


def test_native_disconnected_does_not_allocate():
    runtime=SimpleNamespace(begin_activity=lambda:None,end_activity=lambda:None,
        status=AsyncMock(return_value={"state":"disconnected"}),connect=AsyncMock())
    s=SimpleNamespace(_operation_lock=asyncio.Lock(),runtime=runtime)
    s._active=lambda:BetterColabService._active(s)
    with pytest.raises(MaintenanceConflict):
        asyncio.run(panels.operate(s,None,panels.PanelRequest(action="open")))
    runtime.connect.assert_not_called()


def test_native_busy_does_not_stop():
    runtime=SimpleNamespace(begin_activity=lambda:None,end_activity=lambda:None,_generation=1,
        status=AsyncMock(return_value={"state":"connected"}),provider=SimpleNamespace(run=AsyncMock()))
    s=SimpleNamespace(_operation_lock=asyncio.Lock(),runtime=runtime,panel=SimpleNamespace(generation=1,busy=AsyncMock(return_value=True)))
    s._active=lambda:BetterColabService._active(s)
    with pytest.raises(MaintenanceConflict):
        asyncio.run(panels.operate(s,None,panels.PanelRequest(action="close")))
    runtime.provider.run.assert_not_called()


def test_scripts_are_pinned_and_valid():
    for script in (panels.import_workflows("/content/test"), panels.stop_chat(123,"abc"),
                   engine_remote.backup("test","out","dest")):
        compile(script,"vm","exec")
    models=json.loads((CONTRACT_ROOT/"shared/recipes/catalog.v1.json").read_text("utf8"))["models"]
    for m in models:
        if m["pinnedEnv"]["engine"]=="comfyui":
            v=m["variants"][0]
            assert deployer.FAST_ROOT in deployer.build_install_script(m,v,deployer.FAST_ROOT)
            compile(deployer._program("download",deployer.FAST_ROOT,m,v),"hf","exec")
    with pytest.raises(ValueError):
        deployer._drive_root("/content/other")


def test_hf_direct_skips_drive(tmp_path,monkeypatch):
    data=b"valid"
    spec=dict(filename="llm.gguf",source="source",revision="v",sizeBytes=len(data),
              sha256=hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(cloud_worker,"download",lambda url,p,size:p.write_bytes(data))
    path,hit=cloud_worker.weight({"spec":spec,"fast":True},tmp_path)
    assert not hit and path.read_bytes()==data
    assert cloud_worker.weight({"spec":spec,"fast":True},tmp_path)[1]


def test_comfy_panel_reuses_current_forward(monkeypatch):
    events=[]
    runtime=SimpleNamespace(begin_activity=lambda:None,end_activity=lambda:None,_generation=1,
        status=AsyncMock(return_value={"state":"connected"}),provider=SimpleNamespace(run=AsyncMock()))
    s=SimpleNamespace(_operation_lock=asyncio.Lock(),runtime=runtime,panel=None,jobs=SimpleNamespace(),
                      _guard=lambda:None, engine=SimpleNamespace(active=lambda:SimpleNamespace(panel_drive=False)))
    s._active=lambda:BetterColabService._active(s)
    req=panels.PanelRequest(action="open", modelId="model",variantId="int8")
    panel=panels.Panel(req,9494,1)
    monkeypatch.setattr(panels,"prepare_comfy",AsyncMock(return_value=panel))
    monkeypatch.setattr(panel,"busy",AsyncMock(return_value=False))
    monkeypatch.setattr(panels.webbrowser,"open",lambda url:events.append(url) or True)
    assert asyncio.run(panels.operate(s,None,req))["opened"]
    assert events==["http://127.0.0.1:9494/"] and s.panel is panel
    assert asyncio.run(panels.operate(s,None,panels.PanelRequest(action="close")))["closed"]
    assert s.panel is None and runtime.panel_busy is None


def test_drive_script_and_gguf_manual_session(tmp_path):
    path=Path(panels.__file__).with_name("cloud_worker.py")
    compile(path.read_text(encoding="utf8"),"worker","exec")
    model=json.loads((CONTRACT_ROOT/"shared/recipes/catalog.v1.json").read_text("utf8"))["models"][0]
    script=engine_remote.start("/content/dir","abcd",model,model["variants"][0],"/content/models",8188,panel_drive=True)
    compile(script,"start","exec")
    assert "BetterColab/outputs/ComfyUI" in script and "folder.symlink_to(dest" in script
    assert "llama-server" in path.read_text("utf8")
