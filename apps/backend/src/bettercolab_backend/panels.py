"""Explicit professional sessions on the current Colab VM. No public ingress."""
import asyncio
import re
import secrets
import webbrowser
from typing import Literal

import httpx
from pydantic import Field

from .cloud import Run, CLOUD_MODELS
from .deployer import FAST_ROOT
from .inference_engine import _forward_with_backoff
from .models import WireModel
from .service import MaintenanceConflict, _dict, _require_staged_pins


class PanelRequest(WireModel):
    action: Literal["open", "reopen", "close"]
    kind: Literal["comfy", "chat"] = "comfy"
    source: Literal["drive","hf"] = "drive"
    modelId: str = Field(default="", max_length=96)
    variantId: str = Field(default="", max_length=96)
    workflows: bool = False
    desktopOpen: bool = False


def import_workflows(root):
    # Read native JSON graphs as data only. Never install custom code from Drive.
    return f"""
from pathlib import Path
import json, os
def _import_native():
    source=Path('/content/drive/MyDrive/ComfyUI_Storage/workflows')
    repo=Path({root!r})/'engine'
    dst=repo/'user/default/workflows/Drive'
    if not os.path.ismount('/content/drive') or source.resolve()!=source or not dst.resolve().is_relative_to(repo.resolve()):
        raise ValueError('unsafe workflow directory')
    source.mkdir(parents=True,exist_ok=True)
    dst.mkdir(parents=True,exist_ok=True)
    n=0
    for path in sorted(source.glob('*.json'))[:100]:
        if path.is_symlink() or not path.is_file() or path.stat().st_size>8*1024*1024:
            continue
        try:
            raw=path.read_bytes()
            data=json.loads(raw)
            if not isinstance(data,dict) or not isinstance(data.get('nodes'),list):
                continue
            with (dst/path.name).open('xb') as f:
                f.write(raw)
            n+=1
        except (FileExistsError,ValueError):
            continue
    print('BC_WORKFLOWS',n)
_import_native()
"""


def stop_chat(pid, nonce):
    return f"""
import os,signal,time
from pathlib import Path
def _stop_chat():
    pid={pid!r}
    mark=b'BETTERCOLAB_CHAT='+{nonce.encode()!r}
    def owned():
        try:
            return mark in Path('/proc',str(pid),'environ').read_bytes().split(bytes([0])) and os.getpgid(pid)==pid
        except (FileNotFoundError,ProcessLookupError):
            return False
    if owned():
        os.killpg(pid,signal.SIGTERM)
    for _ in range(100):
        if not owned():
            print('BC_CHAT_CLOSED')
            return
        time.sleep(.1)
    raise RuntimeError('chat still running')
_stop_chat()
"""


class Panel:
    def __init__(self, req, port, generation, nonce="", pid=0):
        self.kind = req.kind
        self.model = req.modelId
        self.port, self.generation = port,generation
        self.nonce, self.pid = nonce,pid
        self.count = 0

    async def busy(self):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.port}",timeout=2,trust_env=False) as client:
            if self.kind=="comfy":
                q=(await client.get("/queue")).raise_for_status().json()
                return bool(q["queue_running"] or q["queue_pending"])
            slots=(await client.get("/slots")).raise_for_status().json()
            return any(slot["is_processing"] for slot in slots)

    def summary(self):
        return dict(kind=self.kind,modelId=self.model,port=self.port,workflows=self.count)


async def prepare_comfy(s,req):
    manifest,variant=s.recipes.variant(req.modelId,req.variantId)
    if manifest["pinnedEnv"]["engine"]!="comfyui":
        raise ValueError("此模型使用独立推理引擎，请切回 Easy。")
    _require_staged_pins(manifest,variant)
    s._check_deploy_cooldown(req.modelId,req.variantId)
    from .inference_engine import h3_trial
    state = _dict(await s.runtime.status())
    if state["vramTotalGb"] < variant["minVramGb"] and not h3_trial(manifest, variant, state, s._settings()):
        raise ValueError("当前显存小于配方最低要求。")
    s._reset(req.modelId,req.variantId)
    s._configure_root()
    d=s.deployer
    previous=d.models_dir
    drive_outputs=bool(s._settings().get("backupToDrive"))
    stage = "verify"
    try:
        for stage in ("auth","instance","drive"):
            await s._stage(stage,"done")
        stage="verify"
        if req.source=="hf":
            d.models_dir=FAST_ROOT
        d.cache_on_ssd=req.source=="drive" and bool(s._settings().get("cacheWeightsOnSsd"))
        await s._stage("verify","running","核验 Drive 权重，跳过已完成文件" if req.source=="drive" else "从 Hugging Face 直拉至实例 SSD")
        report=await d.download(manifest,variant,resume=True,broadcast=False)
        if not report["passed"]:
            raise RuntimeError("权重未通过完整校验，请查看部署日志。")
        await s._stage("verify","done")
        stage="deploy"
        await s._stage("deploy","running","安装锁定环境并准备原生面板")
        if (s.engine.current!=(req.modelId,req.variantId) or getattr(s.runtime,"loaded_source","drive")!=req.source
                or getattr(s.engine.active(),"panel_drive",False)!=drive_outputs):
            if s.engine.current is not None:
                await s.engine.unload_current()
                s.runtime.set_active(None,None)
            await d.install(manifest,variant,skip_pre_scan=True)
            if not (await d.verify(manifest,variant))["passed"]:
                raise RuntimeError("安装后权重发生变化，已中止加载。")
        await s._stage("deploy","done")
        stage="tunnel"
        await s._stage("tunnel","running","复用原实例的 8188 转发")
        s.runtime.panel_drive=drive_outputs
        s.runtime.studio_storage=d.models_dir
        await s._load(manifest,variant)
        s.runtime.loaded_source=req.source
        adapter=s.engine.active()
        await adapter._ensure_engine_link()
        panel=Panel(req,adapter.port,s.runtime._generation)
        if req.workflows:
            reply=await s.runtime.provider.run(import_workflows(adapter.root),timeout=120)
            count=re.search(r"BC_WORKFLOWS (\d+)",reply)
            if not count:
                raise RuntimeError("工作流导入未确认。")
            panel.count=int(count.group(1))
        s._pipeline["overallStatus"]="ready"
        await s._stage("tunnel","done","原生 ComfyUI 已就绪")
        return panel
    except Exception as e:
        await s._error(stage,e)
        raise
    finally:
        s.runtime.panel_drive=False
        s.runtime.studio_storage=None
        d.models_dir=previous
        s._configure_root()


async def operate(s, cloud, req):
    async with s._operation_lock:
        # Only cancel preparation for this exact instance; never cancel release.
        s.panel_task = asyncio.current_task()
        try:
            return await _operate_locked(s, cloud, req)
        except asyncio.CancelledError:
            raise MaintenanceConflict("已停止准备原生面板，请核对实例状态。") from None
        finally:
            s.panel_task = None


async def _operate_locked(s, cloud, req):
    with s._active():
        state=_dict(await s.runtime.status())
        if state["state"]!="connected":
            raise MaintenanceConflict("请先连接 Colab，未自动申请或更换显卡。")
        generation=s.runtime._generation
        panel=s.panel
        if req.action=="open":
            s._guard()
            if getattr(s.jobs,"_unsafe",False) or getattr(s.jobs,"recovery",""):
                raise MaintenanceConflict("请先核对遗留的任务与成品。")
            if req.kind=="comfy":
                panel=await prepare_comfy(s,req)
            else:
                if req.modelId not in CLOUD_MODELS:
                    raise ValueError("请选择已锁定的语言模型。")
                if s.engine.current or state.get("activeModelId"):
                    raise MaintenanceConflict("请先卸载空闲创作模型。")
                port=await _forward_with_backoff(s.runtime)
                nonce=secrets.token_hex(16)
                reply=await cloud.run(Run(modelId=req.modelId,fast=req.source=="hf",seed=req.source=="drive"),panel=nonce)
                if not re.fullmatch(r"[1-9][0-9]{0,8}",reply["text"]):
                    raise RuntimeError("未确认原生聊天引擎启动。")
                panel=Panel(req,port,generation,nonce,int(reply["text"]))
            if generation!=s.runtime._generation:
                raise RuntimeError("实例已变化，已停止打开面板。")
            s.panel=panel
            s.runtime.panel_busy=panel.busy
        if not panel or generation!=panel.generation:
            raise MaintenanceConflict("当前实例没有原生会话。")
        if req.action=="reopen":
            panel.port=await _forward_with_backoff(s.runtime)
        try:
            busy=await panel.busy()
        except (httpx.HTTPError,ValueError,KeyError,TypeError):
            raise RuntimeError("原生面板暂不可达，请点重新打开以恢复原转发。") from None
        if req.action=="close":
            if busy:
                raise MaintenanceConflict("面板仍有任务运行或排队，请等待完成。")
            if panel.kind=="chat":
                result=await s.runtime.provider.run(stop_chat(panel.pid,panel.nonce),timeout=20)
                if "BC_CHAT_CLOSED" not in result:
                    raise RuntimeError("未能确认原生聊天进程退出。")
            elif getattr(s.engine.active(),"panel_drive",False):
                await s.engine.unload_current()
                s.runtime.set_active(None,None)
                s._reset()
                await s._emit_pipeline()
            s.panel=None
            s.runtime.panel_busy=None
            return {"closed":True}
        if not isinstance(panel.port,int) or not 1<=panel.port<=65535:
            raise RuntimeError("转发端口无效。")
        if generation != s.runtime._generation:
            raise MaintenanceConflict("实例已断开，已停止打开原生面板。")
        opened=not req.desktopOpen and await asyncio.to_thread(webbrowser.open,f"http://127.0.0.1:{panel.port}/")
        return dict(**panel.summary(),opened=bool(opened))
