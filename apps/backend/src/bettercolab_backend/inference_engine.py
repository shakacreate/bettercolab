"""Single-active-model inference through the runtime provider's SSH -L tunnel."""

from __future__ import annotations

import asyncio
import math
import os
import re
import secrets
from abc import ABC, abstractmethod
from contextlib import suppress
from pathlib import Path, PurePosixPath
from uuid import uuid4

import httpx

from .gallery_manager import Artifact, EXTENSIONS
from .models import GenerationJob
from .ws_hub import now_iso, sanitize_log


class EngineAdapter(ABC):
    @abstractmethod
    async def load_model(self, manifest, variant) -> int: ...

    @abstractmethod
    async def unload_current(self) -> None: ...

    @abstractmethod
    async def submit_job(self, task_id, params) -> str: ...

    @abstractmethod
    async def cancel_job(self, job_id) -> None: ...


def _parameters(task, params, gpu):
    """Apply defaults, then matching GPU preset, then explicit user overrides."""
    fields = {field["key"]: field for field in task["inputs"]}
    extra = params.keys() - fields.keys() - {"seed"}
    if extra:
        raise ValueError("未知的生成参数：" + ", ".join(sorted(extra)))
    values = {key: f["defaultValue"] for key, f in fields.items() if "defaultValue" in f}
    values.update({k: v for k, v in task["gpuPresets"].get(gpu, {}).items() if k in fields})
    values.update(params)
    for key, field in fields.items():
        if field.get("required") and (key not in values or not str(values[key]).strip()):
            raise ValueError(f"缺少必要参数：{key}")
        if key not in values:
            continue
        kind, value = field["type"], values[key]
        if kind in ("text", "textarea", "image", "audio"):
            valid = isinstance(value, str)
        elif kind in ("number", "slider"):
            valid = type(value) in (int, float) and abs(value) < 1e100 and math.isfinite(value)
            if valid:
                valid = field.get("min", -math.inf) <= value <= field.get("max", math.inf)
                if valid and field.get("step"):
                    ratio = (value - field.get("min", 0)) / field["step"]
                    valid = math.isclose(ratio, round(ratio), abs_tol=1e-7)
        elif kind == "select":
            valid = any(type(value) is type(o["value"]) and value == o["value"] for o in field.get("options", []))
        else:
            valid = kind == "switch" and isinstance(value, bool)
        if not valid:
            raise ValueError(f"参数类型、范围或选项不匹配：{key}")
    seed = values.get("seed", -1)
    if type(seed) is not int or not -1 <= seed < 2**63:
        raise ValueError("seed 必须为 -1 或非负 63 位整数。")
    values["seed"] = secrets.randbits(32) if seed == -1 else seed
    return values


class JobManager:
    def __init__(self, engine, gallery, hub):
        self.engine, self.gallery, self.hub = engine, gallery, hub
        self.jobs: dict[str, GenerationJob] = {}
        self._active: asyncio.Task | None = None
        self._remote: str | None = None
        self._cancel_requested = False
        self._cancel_lock = asyncio.Lock()

    @property
    def busy(self):
        return self._active is not None and not self._active.done()

    async def submit(self, manifest, variant, task_id, params, config, backup_to_drive=None):
        if self.busy:
            raise RuntimeError("已有生成任务，请等待完成后重试。")
        current = getattr(self.engine, "current", (manifest["id"], variant["id"]))
        if current != (manifest["id"], variant["id"]):
            raise RuntimeError("当前引擎与请求的模型或变体不符。")
        task = next((t for t in manifest["tasks"] if t["id"] == task_id), None)
        if task is None:
            raise ValueError("配方不包含此任务。")
        cfg = config if isinstance(config, dict) else config.model_dump()
        backup = cfg["backupToDrive"] and backup_to_drive is not False
        job = GenerationJob(
            id=uuid4().hex, modelId=manifest["id"], variantId=variant["id"],
            taskId=task_id, outputType=task["outputType"], status="queued",
            progress=0.0, params=_parameters(task, params, getattr(self.engine, "gpu", "")),
            createdAt=now_iso(),
        )
        self._remote = None
        self._cancel_requested = False
        self.jobs[job.id] = job
        self._active = asyncio.create_task(self._run(job, manifest, cfg["localOutputDir"], backup))
        return job.model_copy(deep=True)

    async def _run(self, job, manifest, directory, backup):
        runtime = getattr(self.engine, "runtime", None)

        async def progress(percent, label="推理中", eta=None):
            job.progress = max(job.progress, min(float(percent), 100.0))
            job.stepLabel, job.etaSeconds = label, eta
            event = {"jobId": job.id, "progress": job.progress, "stepLabel": label}
            if eta is not None:
                event["etaSeconds"] = eta
            await self.hub.publish("job.progress", event)

        if runtime is not None:
            runtime.begin_activity()
        try:
            if self._cancel_requested:
                raise asyncio.CancelledError
            job.status = "running"
            await progress(1, "提交推理")
            self._remote = await self.engine.submit_job(job.taskId, job.params)
            if self._cancel_requested:
                await self.engine.cancel_job(self._remote)
                raise asyncio.CancelledError
            await progress(5, "等待生成")
            artifact = await self.engine.wait_result(self._remote, progress)
            self._remote = None
            if self._cancel_requested:
                raise asyncio.CancelledError
            job.status = "downloading_result"
            await progress(95, "回传本地")
            item = await self.gallery.save(self.engine, artifact, job, manifest, directory, backup, self.hub)
            job.status = "completed"
            await progress(100, "已保存")
            event = {"jobId": job.id, "localOutputPath": item.localPath}
            if item.driveBackupPath:
                event["driveBackupPath"] = item.driveBackupPath
            await self.hub.publish("job.completed", event)
        except asyncio.CancelledError:
            job.status = "cancelled"
            await progress(job.progress, "已取消")
        except Exception as exc:
            if self._cancel_requested:
                job.status = "cancelled"
                await progress(job.progress, "已取消")
            else:
                job.status = "failed"
                job.errorMessage = sanitize_log(str(exc) or type(exc).__name__)
                await self.hub.publish("job.failed", {"jobId": job.id, "errorMessage": job.errorMessage})
                await self.hub.log("ERROR", "inference", f"{job.id}: {job.errorMessage}")
        finally:
            self._remote = None
            if runtime is not None:
                runtime.end_activity()

    async def cancel(self, job_id):
        async with self._cancel_lock:
            await self._cancel(job_id)

    async def _cancel(self, job_id):
        job = self.jobs[job_id]
        if job.status == "cancelled":
            return
        if job.status not in {"queued", "running"}:
            raise RuntimeError("无法取消已经完成或正在回传的任务。")
        active = self._active
        self._cancel_requested = True
        if self._remote is not None:
            try:
                await self.engine.cancel_job(self._remote)
            except Exception:
                self._cancel_requested = False
                raise
            if not active.done():
                active.cancel()
        await asyncio.shield(active)

    async def drain(self):
        if self._active is not None:
            await asyncio.shield(self._active)

    async def close(self):
        if self.busy:
            latest = next(reversed(self.jobs.values()))
            if latest.status in {"queued", "running"}:
                with suppress(Exception):
                    await asyncio.wait_for(self.cancel(latest.id), timeout=12)
            if self.busy:
                try:
                    await asyncio.wait_for(self.drain(), timeout=15)
                except TimeoutError:
                    self._active.cancel()
                    await asyncio.gather(self._active, return_exceptions=True)


class _TunnelAdapter(EngineAdapter):
    """Remote process lifecycle. Only HTTP and WebSocket over an SSH loopback forward."""

    def __init__(self, runtime, config, *, transport=None):
        self.runtime, self.config, self.transport = runtime, config, transport
        self.http: httpx.AsyncClient | None = None
        self.port = None
        self.pid = None
        self._ticket: dict[str, str] = {}
        self.client_id = uuid4().hex
        self._tunnel_lock = asyncio.Lock()
        self._allow_test_reconnect = False

    def _can_reconnect(self) -> bool:
        return self.transport is None or self._allow_test_reconnect

    def _make_http(self, port: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", transport=self.transport,
            timeout=httpx.Timeout(45, connect=4), trust_env=False, follow_redirects=False,
        )

    async def _reopen_tunnel(self, *, force: bool = False) -> None:
        """在 SSH 本地端口转发意外断开后重建转发并更新 HTTP 客户端。"""
        if not self._can_reconnect():
            return
        async with self._tunnel_lock:
            provider = self.runtime.provider
            if force and hasattr(provider, "reset_forward"):
                await provider.reset_forward()
            new_port = await provider.forward(8188)
            if new_port != self.port or self.http is None:
                old_http = self.http
                self.port = new_port
                self.http = self._make_http(new_port)
                if old_http is not None:
                    await old_http.aclose()
                if (
                    hasattr(self.runtime, "set_active")
                    and hasattr(self, "manifest")
                    and hasattr(self, "variant")
                ):
                    self.runtime.set_active(self.manifest["id"], self.variant["id"], self.port)

    def prepare(self):
        pass

    async def ready(self):
        pass

    async def load_model(self, manifest, variant):
        from . import engine_remote
        from .deployer import engine_root

        self.manifest, self.variant = manifest, variant
        self.root = engine_root(manifest, variant)
        self.session = uuid4().hex
        self.output = f"{self.root}/runs/{self.session}/output"
        self.prepare()
        cfg = self.config.get() if not isinstance(self.config, dict) else self.config
        storage = cfg["driveModelsRoot"] if isinstance(cfg, dict) else cfg.driveModelsRoot
        provider = self.runtime.provider
        script = engine_remote.start(self.root, self.session, manifest, variant, storage, 8188)
        response = await provider.run(script, timeout=60)
        match = re.search(r"^BC_START (\d+) (\d+)$", response, re.M)
        if not match:
            raise RuntimeError("未收到远端进程与显存基线。")
        self.pid, self.baseline = map(int, match.groups())
        try:
            self.port = await provider.forward(8188)
            self.http = self._make_http(self.port)
            async with asyncio.timeout(300):
                for attempt in range(300):
                    try:
                        devices = (await self._get("/system_stats"))["devices"]
                        break
                    except httpx.TransportError:
                        if attempt % 5 == 0 and "BC_ALIVE 1" not in await provider.run(engine_remote.alive(self.pid)):
                            detail = ""
                            try:
                                tail = (await provider.run(
                                    engine_remote.tail_log(self.root, self.session), timeout=10
                                )).strip()
                            except Exception:
                                tail = ""
                            if tail:
                                detail = " | " + sanitize_log(tail[-500:])
                            raise RuntimeError(
                                f"引擎启动失败，检查锁定依赖：{self.root}/runs/{self.session}/engine.log{detail}"
                            )
                        await asyncio.sleep(1)
                else:
                    raise TimeoutError("引擎未就绪。")
            if not any(d["type"] == "cuda" and d["vram_total"] > 0 for d in devices):
                raise RuntimeError("引擎未识别 CUDA 设备。")
            await self.ready()
            return self.port
        except BaseException:
            try:
                await asyncio.shield(self._stop())
            finally:
                await self.aclose()
            raise

    async def _get(self, path):
        return (await self.http.get(path)).raise_for_status().json()

    async def _post(self, path, payload):
        return (await self.http.post(path, json=payload)).raise_for_status()

    async def _stop(self):
        from . import engine_remote

        if self.pid is None:
            return
        script = engine_remote.stop(self.pid, self.session, self.baseline)
        result = await self.runtime.provider.run(script, timeout=35)
        match = re.search(r"^BC_STOP (\d+)$", result, re.M)
        if not match or int(match[1]) > self.baseline + 64:
            raise RuntimeError("显存尚未回落到加载前基线，已阻止切换。")
        self.pid = None

    async def unload_current(self):
        if self.pid is None:
            return
        # ComfyUI /free is asynchronous. Free the allocator inside the owning
        # process, then terminate only this engine and verify *driver* memory.
        await self._post("/free", {"unload_models": True, "free_memory": True})
        await asyncio.sleep(0.6)
        await self._stop()
        await self.aclose()

    async def aclose(self):
        if self.http:
            await self.http.aclose()
        self.http = self.port = self.pid = None

    async def build_request(self, task, params):
        return {"task": task["id"], "params": params}

    async def submit_job(self, task_id, params):
        task = next(t for t in self.manifest["tasks"] if t["id"] == task_id)
        data = await self.build_request(task, params)
        result = (await self._post("/prompt", data)).json()
        ticket = result.get("prompt_id", "")
        if not isinstance(ticket, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", ticket):
            raise RuntimeError("引擎未返回有效任务 ID。")
        self._ticket[ticket] = task["outputType"]
        return ticket

    async def cancel_job(self, job_id):
        if job_id not in self._ticket:
            return
        await self._post("/interrupt", {"prompt_id": job_id})
        self._ticket.pop(job_id, None)

    def _artifact(self, outputs, kind):
        for node in outputs.values():
            for field in ("videos", "gifs", "audio", "images", "artifacts"):
                for f in node.get(field, []):
                    if not isinstance(f, dict) or f.get("type", "output") != "output":
                        continue
                    filename = f.get("filename", "")
                    sub = PurePosixPath(f.get("subfolder", ""))
                    if (not isinstance(filename, str) or not filename or PurePosixPath(filename).name != filename
                            or sub.is_absolute() or ".." in sub.parts or "\\" in str(sub / filename)
                            or "\0" in str(sub / filename)):
                        raise RuntimeError("推理引擎返回了非法路径。")
                    if PurePosixPath(filename).suffix.lower() in EXTENSIONS[kind]:
                        return Artifact(filename, str(PurePosixPath(self.output) / sub / filename))
        raise RuntimeError("已结束的推理任务未提供所选类型的成品。")

    async def wait_result(self, job_id, progress):
        # Poll history even when the optional Comfy progress feed is unavailable.
        from . import engine_remote

        kind = self._ticket[job_id]
        consecutive_errors = 0
        try:
            async with asyncio.timeout(3 * 60 * 60):
                while True:
                    try:
                        response = await self._get(f"/history/{job_id}")
                        consecutive_errors = 0
                    except httpx.TransportError:
                        consecutive_errors += 1
                        if not self._can_reconnect() or consecutive_errors > 5:
                            raise
                        if self.pid is not None:
                            alive_out = await self.runtime.provider.run(engine_remote.alive(self.pid))
                            if "BC_ALIVE 1" not in alive_out:
                                detail = ""
                                try:
                                    tail = (await self.runtime.provider.run(
                                        engine_remote.tail_log(self.root, self.session), timeout=10
                                    )).strip()
                                except Exception:
                                    tail = ""
                                if tail:
                                    detail = " | " + sanitize_log(tail[-500:])
                                raise RuntimeError(f"远端推理引擎已意外退出（可能显存不足或崩溃）。{detail}")
                        await self._reopen_tunnel(force=(consecutive_errors >= 2))
                        await asyncio.sleep(1.5)
                        continue
                    record = response.get(job_id)
                    if record:
                        status = record.get("status", {})
                        if status.get("status_str") in {"error", "cancelled", "failed"}:
                            raise RuntimeError("远端任务失败或中断。请核对模型、显存以及锁定版本。")
                        if status.get("completed") is True or status.get("status_str") == "success":
                            return self._artifact(record["outputs"], kind)
                    await asyncio.sleep(0.7)
        finally:
            self._ticket.pop(job_id, None)

    def _subfolder(self, artifact):
        path = PurePosixPath(artifact.remote_path)
        if path.name != artifact.filename or ".." in path.parts:
            raise ValueError("输出路径异常。")
        sub = path.relative_to(self.output).parent
        return "" if str(sub) == "." else str(sub)

    async def download(self, artifact, target: Path):
        params = {"filename": artifact.filename, "subfolder": self._subfolder(artifact), "type": "output"}
        for attempt in range(2):
            try:
                async with self.http.stream("GET", "/view", params=params, headers={"Accept-Encoding": "identity"}) as resp:
                    resp.raise_for_status()
                    if resp.headers.get("content-type", "").lower().startswith(("text/", "application/json")):
                        raise RuntimeError("引擎返回了错误信息而非成品。")
                    size = 0
                    expected = resp.headers.get("content-length")
                    with target.open("wb") as out:
                        async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                            size += out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    if not size or (expected is not None and size != int(expected)):
                        raise RuntimeError("回传未完成，文件字节不匹配。")
                    return
            except httpx.TransportError:
                if attempt == 0 and self._can_reconnect():
                    await self._reopen_tunnel(force=True)
                    continue
                raise

    async def backup(self, artifact, destination):
        from . import engine_remote

        self._subfolder(artifact)
        script = engine_remote.backup(artifact.remote_path, self.output, destination)
        result = await self.runtime.provider.run(script, timeout=600)
        if not re.search(r"^BC_BACKUP [1-9][0-9]*$", result, re.M):
            raise RuntimeError("Drive 未返回成功备份的字节数。")


class NativePythonAdapter(_TunnelAdapter):
    """Diffusers or repository-pinned native Python, using the embedded worker."""

    async def cancel_job(self, job_id):
        await super().cancel_job(job_id)
        # Do not tell the caller the GPU is free before a cooperative cancel has finished.
        async with asyncio.timeout(30):
            while not (await self._get(f"/history/{job_id}")).get(job_id):
                await asyncio.sleep(0.3)


_NODE_STAGE_HINTS = {
    "CLIPLoader": (7, "正在加载文本编码器到内存（首次冷加载约 1~2 分钟）"),
    "DualCLIPLoader": (7, "正在加载文本编码器到内存（首次冷加载约 1~2 分钟）"),
    "UNETLoader": (10, "正在加载主模型权重到显存"),
    "CheckpointLoaderSimple": (10, "正在加载主模型权重到显存"),
    "DiffusionModelLoader": (10, "正在加载主模型权重到显存"),
    "VAELoader": (12, "正在加载视频/音频编解码器"),
    "LoraLoaderModelOnly": (13, "正在挂载加速 LoRA"),
    "LoraLoader": (13, "正在挂载加速 LoRA"),
    "CLIPTextEncode": (15, "正在编码提示词"),
    "LoadImage": (17, "正在编码首尾帧与参考图"),
    "MiniMaxH3ImageToVideo": (17, "正在编码首尾帧与参考图"),
    "MiniMaxH3ReferenceToVideo": (17, "正在编码首尾帧与参考图"),
    "WanImageToVideo": (17, "正在编码首尾帧与参考图"),
    "WanFirstLastFrameToVideo": (17, "正在编码首尾帧与参考图"),
    "KSampler": (18, "正在初始化采样器"),
    "SamplerCustomAdvanced": (18, "正在初始化采样器"),
    "VAEDecode": (93, "正在解码高清视频与音频"),
    "VAEDecodeAudio": (93, "正在解码高清视频与音频"),
    "CreateVideo": (93, "正在解码高清视频与音频"),
    "SaveVideo": (95, "正在封装成品并准备回传"),
    "SaveImage": (95, "正在封装成品并准备回传"),
    "SaveAudio": (95, "正在封装成品并准备回传"),
}


class ComfyUIAdapter(_TunnelAdapter):
    """ComfyUI uses lazy model loading. Resolve engine nodes before declaring ready."""

    def __init__(self, runtime, config, *, transport=None):
        super().__init__(runtime, config, transport=transport)
        self._node_types: dict[str, dict[str, str]] = {}
        self._last_graph_nodes: dict[str, str] = {}

    def prepare(self):
        from .workflows import load_graphs

        folder = Path(getattr(self.config, "state_dir", Path.home() / ".bettercolab"))
        self.graphs = load_graphs(folder, self.manifest, self.variant)
        self._node_types.clear()
        self._last_graph_nodes = {}

    async def ready(self):
        capabilities = await self._get("/object_info")
        missing = sorted({n["class_type"] for graph in self.graphs.values() for n in graph.values()
                          if n["class_type"] not in capabilities})
        if missing:
            raise RuntimeError("锁定版本不支持工作流节点：" + ", ".join(missing))
        # Check the model filenames exposed by the corresponding loader node,
        # where the node advertises them instead of an untyped free string.
        names = {"$file." + f["id"]: f["filename"] for f in self.variant["files"]}
        for graph in self.graphs.values():
            for node in graph.values():
                specs = capabilities[node["class_type"]].get("input", {}).get("required", {})
                for key, raw in node["inputs"].items():
                    if isinstance(raw, str) and raw in names and key in specs:
                        choices = specs[key][0]
                        if isinstance(choices, list) and names[raw] not in choices:
                            raise RuntimeError(f"引擎加载器未找到 {names[raw]}。")

    async def build_request(self, task, params):
        from .workflows import compile_graph

        if task["id"] not in self.graphs:
            raise RuntimeError("当前任务缺少与锁定模型匹配的推理图。")
        bound = dict(params)
        for field in task["inputs"]:
            if field["type"] not in ("image", "audio") or field["key"] not in bound:
                continue
            source = Path(bound[field["key"]]).expanduser()
            suffix = source.suffix.lower()
            if (not source.is_absolute() or source.is_symlink() or not source.is_file()
                    or suffix not in EXTENSIONS[field["type"]] or source.stat().st_size > 128 << 20):
                raise ValueError("请输入有效的本地图片或音频文件绝对路径（上限 128 MiB）。")
            with source.open("rb") as content:
                reply = await self.http.post("/upload/image", files={"image": (uuid4().hex + suffix, content)})
                name = reply.raise_for_status().json()["name"]
            if not isinstance(name, str) or PurePosixPath(name).name != name or "\\" in name:
                raise ValueError("引擎返回了无效的输入名。")
            bound[field["key"]] = name
        graph = compile_graph(self.graphs[task["id"]], self.variant, bound)
        self._last_graph_nodes = {str(nid): str(node.get("class_type", "")) for nid, node in graph.items()}
        return {"client_id": self.client_id, "prompt": graph}

    async def submit_job(self, task_id, params):
        self._last_graph_nodes = {}
        ticket = await super().submit_job(task_id, params)
        if self._last_graph_nodes:
            self._node_types[ticket] = self._last_graph_nodes
        return ticket

    async def cancel_job(self, job_id):
        # This sidecar owns the process and runs one job at a time; never clear unrelated jobs.
        await self._post("/queue", {"delete": [job_id]})
        await super().cancel_job(job_id)

    async def _watch(self, job_id, progress):
        import json
        from websockets.asyncio.client import connect
        from websockets.exceptions import WebSocketException

        while self.port is not None:
            try:
                async with connect(f"ws://127.0.0.1:{self.port}/ws?clientId={self.client_id}",
                                   proxy=None, open_timeout=5, close_timeout=1) as ws:
                    async for frame in ws:
                        if isinstance(frame, bytes):
                            continue
                        event = json.loads(frame)
                        data = event.get("data", {})
                        if event.get("type") == "executing" and data.get("prompt_id") == job_id:
                            node_id = str(data.get("node") or "")
                            cls = self._node_types.get(job_id, {}).get(node_id, "")
                            if cls in _NODE_STAGE_HINTS:
                                pct, hint = _NODE_STAGE_HINTS[cls]
                                await progress(pct, hint)
                        elif event.get("type") == "progress" and data.get("prompt_id") == job_id:
                            mx = data.get("max", 0)
                            if mx > 0:
                                val = data.get("value", 0)
                                await progress(min(92, 18 + 74 * val / mx), f"正在采样第 {val}/{mx} 步")
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError, WebSocketException, TimeoutError):
                if self.port is None:
                    return
                await asyncio.sleep(1.5)

    async def wait_result(self, job_id, progress):
        watcher = asyncio.create_task(self._watch(job_id, progress)) if self.transport is None else None
        try:
            return await super().wait_result(job_id, progress)
        finally:
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            self._node_types.pop(job_id, None)


class InferenceEngine(EngineAdapter):
    """Common lifecycle for the service's verified model/variant pair."""

    def __init__(self, runtime, config, *, transport=None):
        self.runtime, self.config, self.transport = runtime, config, transport
        self._adapter = None
        self.current = None
        self.gpu = ""

    @property
    def port(self):
        return self._adapter.port if self._adapter else None

    def preflight(self, manifest, variant):
        """Prove that local execution inputs exist before an allocation or install."""
        if manifest.get("recipeStatus") != "template_needs_pin":
            return
        if manifest["id"] == "cosyvoice-2" and not any(
            f["filename"] == "spk2info.pt" for f in variant["files"]
        ):
            raise ValueError("CosyVoice2 当前锁定的是零样本权重；内置声音预设和二进制依赖尚未通过验证，未开始部署。")
        if manifest["pinnedEnv"]["engine"] == "comfyui":
            from .workflows import load_graphs
            try:
                load_graphs(self.config.state_dir, manifest, variant)
            except RuntimeError as exc:
                raise ValueError("没有适用于该版本的可信推理图，未开始部署。请先准备锁定的 API 工作流。") from exc

    async def load_model(self, manifest, variant):
        if self.current is not None:
            raise RuntimeError("前一模型尚未释放，拒绝叠加加载。")
        status = await self.runtime.status()
        self.gpu = status["gpuTier"]
        if status["vramTotalGb"] < variant["minVramGb"]:
            raise RuntimeError("实例显存低于配方最低要求。")
        adapter_type = {
            "comfyui": ComfyUIAdapter, "custom": NativePythonAdapter, "diffusers": NativePythonAdapter
        }[manifest["pinnedEnv"]["engine"]]
        adapter = adapter_type(self.runtime, self.config, transport=self.transport)
        port = await adapter.load_model(manifest, variant)
        self._adapter = adapter
        self.current = manifest["id"], variant["id"]
        return port

    async def unload_current(self):
        if self._adapter:
            await self._adapter.unload_current()
            self.current = self._adapter = None

    async def aclose(self):
        if self._adapter:
            await self._adapter.aclose()
        self.current = self._adapter = None

    def active(self):
        if not self._adapter:
            raise RuntimeError("未加载模型。")
        return self._adapter

    async def submit_job(self, task_id, params):
        return await self.active().submit_job(task_id, params)

    async def cancel_job(self, job_id):
        await self.active().cancel_job(job_id)

    async def wait_result(self, job_id, progress):
        return await self.active().wait_result(job_id, progress)

    async def download(self, artifact, target):
        await self.active().download(artifact, target)

    async def backup(self, artifact, destination):
        await self.active().backup(artifact, destination)
