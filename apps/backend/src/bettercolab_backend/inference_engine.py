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

from .config import io_path
from . import chain, cloud_jobs
from .gallery_manager import Artifact, EXTENSIONS
from .models import GenerationJob
from .ws_hub import now_iso, sanitize_log
from .ssh_transport import ForwardRateLimited


class EngineAdapter(ABC):
    @abstractmethod
    async def load_model(self, manifest, variant) -> int: ...

    @abstractmethod
    async def unload_current(self) -> None: ...

    @abstractmethod
    async def submit_job(self, task_id, params) -> str: ...

    @abstractmethod
    async def cancel_job(self, job_id) -> None: ...


def h3_trial(manifest, variant, state, settings):
    return (settings.get("experimentalT4H3") is True and state.get("gpuTier") == "T4"
            and 14 <= state.get("vramTotalGb", 0) < 22
            and manifest["id"] == "minimax-h3" and variant["id"] == "int8")


def check_trial(task, values, count, chain):
    if (task not in {"t2v", "i2v"} or count != 1 or chain
            or values.get("resolution") not in ("512x288", "288x512")
            or values.get("durationSec") != 3 or not 15 <= values.get("steps", 0) <= 18):
        raise ValueError("T4 实验仅支持单条文生或图生视频，512×288 或 288×512，3 秒，15–18 步。")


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
        if kind in ("text", "textarea", "image", "audio", "video"):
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
    if task["id"] == "flf2v" and not (values.get("firstFrame") or values.get("lastFrame")):
        raise ValueError("请至少选择首帧或尾帧。")
    if task["id"] == "ref2v" and values.get("keepSourceAudio") and not values.get("refVideo"):
        raise ValueError("保留原声需要上传带音轨的源视频。")
    if task["id"] == "ref2v" and values.get("editMode") in {"face", "person"}:
        if not values.get("refImage") or not values.get("refVideo"):
            raise ValueError("换脸或换人需要参考图和源视频。")
    if task["id"] == "ref2v" and not any(values.get(k) for k in ("refImage", "refAudio", "refVideo")):
        raise ValueError("请选择至少一种参考素材。")
    if task["id"] == "tts" and "referenceText" in fields:
        if bool(values.get("refAudio")) != bool(values.get("referenceText", "").strip()):
            raise ValueError("请同时填写参考音频和逐字稿，或同时留空使用官方示例。")
        if len(values["text"]) > 1500 or len(values.get("referenceText", "")) > 500:
            raise ValueError("台词最多 1500 字，参考音频逐字稿最多 500 字。")
    seed = values.get("seed", -1)
    if type(seed) is not int or not -1 <= seed < 2**63:
        raise ValueError("seed 必须为 -1 或非负 63 位整数。")
    values["seed"] = secrets.randbits(32) if seed == -1 else seed
    return values


class RemoteJobFailed(RuntimeError):
    """远端历史已确认失败，允许按排程跳过。"""


class SubmissionUnconfirmed(RuntimeError):
    """提交请求发出后未能确认结果，禁止自动重复提交。"""


class JobManager:
    def __init__(self, engine, gallery, hub):
        self.engine, self.gallery, self.hub = engine, gallery, hub
        self.jobs: dict[str, GenerationJob] = {}
        self._active: asyncio.Task | None = None
        self._remote: str | None = None
        self._cancel_requested = False
        self._cancel_lock = asyncio.Lock()

        self._worker = None
        self._pending = {}
        self._running = None
        self.paused = self.pause_on_error = self.auto_disconnect = False
        self.releasing = False
        self._outputs = []
        self._unsafe = False
        self.recovery = ""
        self._finishing = False
        self._closing = False

    @property
    def busy(self):
        return bool(self._pending or self._running or self.releasing or self._finishing)

    def snapshot(self):
        return {"paused": self.paused, "pauseOnError": self.pause_on_error,
                "autoDisconnect": self.auto_disconnect, "pending": list(self._pending),
                "releasing": self.releasing, "recovery": self.recovery}

    async def _notify(self):
        await self.hub.publish("queue.updated", self.snapshot())

    def _kick(self):
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._schedule())

    async def change(self, *, paused=None, pauseOnError=None, autoDisconnect=None, pending=None):
        if self.releasing:
            raise RuntimeError("正在释放实例，请稍候。")
        if pending is not None:
            if len(pending) != len(self._pending) or set(pending) != self._pending.keys():
                raise ValueError("排队项已改变，请刷新后再调整。")
            for i, key in enumerate(pending):
                job = self.jobs[key]
                if job.segment and any(self.jobs[prev].batchId == job.batchId and
                                       self.jobs[prev].segment > job.segment for prev in pending[:i]):
                    raise ValueError("连续分镜必须保持原有顺序。")
            self._pending = {key: self._pending[key] for key in pending}
        if paused is False and self.recovery and self._unsafe and getattr(self.engine, "_adapter", None):
            raise RuntimeError("请先核对原任务并取回成品。")
        if paused is not None:
            self.paused = paused
        if pauseOnError is not None:
            self.pause_on_error = pauseOnError
        if autoDisconnect is not None:
            self.auto_disconnect = autoDisconnect
        if self._pending:
            self._kick()
        await self._notify()
        return self.snapshot()

    async def submit(self, manifest, variant, task_id, params, config, backup_to_drive=None,
                     *, count=1, autoDisconnect=None, pauseOnError=None, shots=None, redrawId=None):
        if self.releasing or self._finishing:
            raise RuntimeError("队列正在结束，请刷新实例状态。")
        if not 1 <= count <= 64:
            raise ValueError("单次抽卡次数应在 1 至 64 之间。")
        current = getattr(self.engine, "current", (manifest["id"], variant["id"]))
        if current != (manifest["id"], variant["id"]):
            raise RuntimeError("当前引擎与请求的模型或变体不符。")
        task = next((t for t in manifest["tasks"] if t["id"] == task_id), None)
        if task is None or task.get("variantId", variant["id"]) != variant["id"]:
            raise ValueError("配方不包含此任务。")
        cfg = config if isinstance(config, dict) else config.model_dump()
        if getattr(self.engine, "t4_trial", False):
            if not cfg.get("experimentalT4H3"):
                raise ValueError("已关闭 T4 实验模式，请先卸载实验引擎。")
            check_trial(task_id, params, count, shots or redrawId)
        backup = cfg["backupToDrive"] and backup_to_drive is not False
        batch = uuid4().hex
        if shots or redrawId:
            chain.require_ffmpeg()
            if (manifest["id"] != "minimax-h3" or task_id not in {"t2v", "i2v"} or count != 1
                    or (shots and redrawId)):
                raise ValueError("分镜链仅支持 MiniMax H3 文生或首帧视频，单次一条链。")
        if redrawId:
            item = next((i for i in self.gallery.list_items(cfg["localOutputDir"]) if i.id == redrawId), None)
            if not item or not item.segment or (item.modelId, item.variantId, item.taskId) != (*current, task_id):
                raise ValueError("找不到匹配的原始分镜。")
            batch, params = item.batchId, {**item.params, "seed": -1}
        if shots:
            count = len(shots)
        seeds = secrets.SystemRandom().sample(range(2**32), count) if count > 1 else [None]
        created = []
        for number, seed in enumerate(seeds, 1):
            values = dict(params) if seed is None else {**params, "seed": seed}
            extra = {}
            if shots:
                shot = shots[number - 1]
                if not shot["prompt"].strip():
                    raise ValueError("每段分镜需填写提示词。")
                extra = {"segment": number, "segmentCount": count}
                if number > 1:
                    task = next(t for t in manifest["tasks"] if t["id"] == "i2v")
                    values = {k: values[k] for k in ("resolution", "withAudio", "seed") if k in values}
                    values["firstFrame"] = "等待上一段尾帧"
                values["prompt"] = "，".join(filter(None, [params.get("prompt"), shot["prompt"],
                                                        shot.get("camera"), shot.get("sound")]))
                values["durationSec"] = shot["durationSec"]
            elif redrawId:
                extra = {"segment": item.segment, "segmentCount": item.segmentCount}
            created.append(GenerationJob(
                id=uuid4().hex, batchId=batch, modelId=manifest["id"], variantId=variant["id"],
                **extra, taskId=task["id"], outputType=task["outputType"], status="queued",
                progress=0.0, params=_parameters(task, values, getattr(self.engine, "gpu", "")),
                createdAt=now_iso(),
            ))
        # 整批先校验再入队，中间不让出事件循环。
        for job in created:
            self.jobs[job.id] = job
            self._pending[job.id] = (job, manifest, cfg["localOutputDir"], backup)
        receipt = created[0].model_copy(deep=True)
        await self.change(autoDisconnect=autoDisconnect, pauseOnError=pauseOnError)
        return receipt

    async def _schedule(self):
        while self._pending and not self.paused:
            key = next(iter(self._pending))
            args = self._pending.pop(key)
            self._running = job = args[0]
            self._cancel_requested = self._interrupt_sent = False
            self._active = asyncio.create_task(self._run(*args))
            await self._notify()
            try:
                await self._active
            except asyncio.CancelledError:
                if not self._closing:
                    raise
            async with self._cancel_lock:
                self._running = self._active = None
            if job.status == "completed":
                self._outputs.append(job.localOutputPath)
            if job.status == "failed" and self.pause_on_error and self._pending:
                self.paused = True
            await self._notify()
        if self._pending:
            return
        self._finishing = True
        try:
            if self.auto_disconnect:
                self.auto_disconnect = False
                self.releasing = True
                await self._notify()
                if self._unsafe or not self._outputs or not all(p and io_path(p).is_file() and io_path(p).stat().st_size
                                           for p in self._outputs):
                    await self.hub.log("ERROR", "jobs", "成品回传未确认，已阻止自动释放。请核对计费并手动断开。")
                else:
                    await self.engine.runtime.disconnect()
        except Exception as exc:
            await self.hub.log("ERROR", "jobs", f"未确认自动释放，请检查计费并手动断开：{exc}")
        finally:
            self._outputs.clear()
            self.releasing = self._finishing = False
            self._worker = None
            await self._notify()

    async def _run(self, job, manifest, directory, backup):
        runtime = getattr(self.engine, "runtime", None)
        receipt = None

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
            started = asyncio.get_running_loop().time()
            job.startedAt = now_iso()
            job.gpuTier = getattr(self.engine, "gpu", None) or None
            job.status = "running"
            if job.segment and job.segment > 1:
                await progress(1, "提取上一段尾帧")
                job.params["firstFrame"] = await chain.last_frame(self.gallery, directory, job)
                if self._cancel_requested:
                    raise asyncio.CancelledError
            await progress(1, "提交推理")
            from . import delivery, recovery
            adapter = getattr(self.engine, "_adapter", None)
            managed = isinstance(adapter, _TunnelAdapter) and adapter.transport is None
            remote_worker = managed and isinstance(adapter, ComfyUIAdapter) and hasattr(
                adapter.runtime.provider, "read_job_receipt")
            job._backup_requested = backup
            job.cloudState = "waiting" if backup else "off"
            if managed:
                adapter.check_session()
                adapter.client_id = job.id
                try:
                    adapter.vm_job = job if remote_worker else None
                    receipt = recovery.remember(self.engine, job, cloud_jobs.ticket(job.id) if remote_worker else job.id)
                except Exception as exc:
                    code = getattr(exc, "winerror", None) or getattr(exc, "errno", "")
                    detail = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else ""
                    raise RuntimeError(f"恢复记录预写或主机核验失败，未提交（{type(exc).__name__} {code}）{detail}") from exc
                if remote_worker:
                    await progress(2, "准备云端工作流")
                elif backup:
                    await progress(2, "准备云端独立保存")
                    await delivery.arm(adapter, job)
                if self._cancel_requested:
                    raise asyncio.CancelledError
            try:
                self._remote = await self.engine.submit_job(job.taskId, job.params)
            except SubmissionUnconfirmed as exc:
                if remote_worker or not managed or not backup:
                    raise
                await progress(3, "连接恢复中 · 只核对原任务回执")
                try:
                    self._remote = (await delivery.read_live(adapter, job))["ticket"]
                    adapter._ticket[self._remote] = job.outputType
                except Exception:
                    raise exc
            job.remoteId = self._remote
            if managed:
                try:
                    recovery.remember(self.engine, job, job.remoteId)
                except Exception as exc:
                    code = getattr(exc, "winerror", None) or getattr(exc, "errno", "")
                    await self.hub.log("WARN", "jobs", f"更新任务编号失败（{type(exc).__name__} {code}），已保留预写记录。")
            if self._cancel_requested:
                if not self._interrupt_sent:
                    self._interrupt_sent = True
                    await self.engine.cancel_job(self._remote)
                raise asyncio.CancelledError
            await progress(5, "等待生成")
            artifact = await self.engine.wait_result(self._remote, progress)
            self._remote = None
            if self._cancel_requested:
                raise asyncio.CancelledError
            job.status = "downloading_result"
            await progress(95, "生成完成 · 核对云端回执" if backup else "生成完成 · 回传本地")
            if remote_worker:
                if job.cloudState == "failed":
                    await self.hub.log("WARN", "gallery", "云端备份失败，正在取回实例上的已校验成品。")
                await progress(96, "Drive 已校验 · 回传本地" if job.driveBackupPath else "生成完成 · 校验本地文件")
                await self._notify()
            elif managed and backup:
                await delivery.confirm(adapter, job, job.remoteId, self.hub)
                if job.cloudState == "unknown":
                    self._unsafe = True
                await progress(96, "Drive 已校验 · 回传本地" if job.driveBackupPath else "Drive 未确认 · 回传本地")
                await self._notify()
            item = await self.gallery.save(self.engine, artifact, job, manifest, directory, backup and not managed, self.hub)
            if job.segment and job.segment == job.segmentCount:
                await progress(99, "无损拼接分镜")
                try:
                    await chain.stitch(self.gallery, directory, job.batchId)
                except Exception as exc:
                    await self.hub.log("ERROR", "jobs", f"分段已保存，自动拼接失败，可在画廊重试：{exc}")
            job.elapsedSeconds = max(1, round(asyncio.get_running_loop().time() - started))
            job.status = "completed"
            await progress(100, "已保存")
            event = {"jobId": job.id, "localOutputPath": item.localPath}
            if item.driveBackupPath:
                event["driveBackupPath"] = item.driveBackupPath
            await self.hub.publish("job.completed", event)
        except asyncio.CancelledError:
            if self._closing and not self._cancel_requested:
                job.status, job.stepLabel = "unconfirmed", "已停止本机跟踪，待核对"
                self._unsafe = True
                return
            job.status = "cancelled"
            if job.cloudState == "waiting":
                job.cloudState = "failed"
            await progress(job.progress, "已取消")
        except Exception as exc:
            # 断网或回执丢失时，远端可能仍在生成，不能把空队列视为安全释放凭据。
            uncertain = isinstance(exc, SubmissionUnconfirmed) or (
                self._remote is not None and not isinstance(exc, RemoteJobFailed)
            )
            if job.cloudState == "waiting":
                job.cloudState = "unknown" if uncertain else "failed"
            if uncertain or job.status == "downloading_result":
                self._unsafe = True
            if uncertain:
                self.paused = True
                await self.hub.log("WARN", "jobs", "远端任务状态未知，已暂停后续排程并阻止队列自动断卡。请核对任务和计费，闲置保护仍有效。")
            if uncertain or job.status == "downloading_result":
                self.paused = True
                label = "原任务待核对" if uncertain else "生成完成，本地回传待重试"
                job.status, job.stepLabel = "unconfirmed", label
                job.errorMessage = sanitize_log(str(exc) or type(exc).__name__)
                self.recovery = label + "。已暂停排程，请核对成品和计费。"
                await self.hub.log("WARN", "jobs", f"{label}（{type(exc).__name__}）{job.errorMessage}")
            elif self._cancel_requested:
                job.status = "cancelled"
                await progress(job.progress, "已取消")
            else:
                job.status = "failed"
                job.stepLabel = "引擎拒绝或执行失败" if isinstance(exc, RemoteJobFailed) else "提交失败"
                job.errorMessage = sanitize_log(str(exc) or type(exc).__name__)
                await self.hub.publish("job.failed", {"jobId": job.id, "errorMessage": job.errorMessage})
                await self.hub.log("ERROR", "inference", f"{job.id}: {job.errorMessage}")
        finally:
            self._remote = None
            if receipt and (job.status in {"completed", "cancelled"} or
                            job.status == "failed"):
                with suppress(OSError):
                    receipt.unlink(missing_ok=True)
            if runtime is not None:
                runtime.end_activity()

    async def cancel(self, job_id):
        async with self._cancel_lock:
            job = self.jobs[job_id]
            if job.status == "cancelled":
                return
            if job_id in self._pending:
                del self._pending[job_id]
                job.status, job.stepLabel = "cancelled", "已取消排队"
                self._kick()
                await self._notify()
                return
            if job is not self._running or job.status not in {"queued", "running"}:
                raise RuntimeError("无法取消已经完成或正在回传的任务。")
            self._cancel_requested = True
            if self._remote is not None:
                try:
                    self._interrupt_sent = True
                    await self.engine.cancel_job(self._remote)
                except Exception:
                    self._cancel_requested = False
                    raise
                if not self._active.done():
                    self._active.cancel()
            await asyncio.shield(self._active)
        if not self._pending:
            await self.drain()

    async def drain(self):
        if self._worker is not None:
            await asyncio.shield(self._worker)

    def reset_session(self):
        self.recovery = ""
        self.auto_disconnect = self.paused = False
        for key in self._pending:
            self.jobs[key].status = "cancelled"
        self._pending.clear()
        self._outputs.clear()
        self._unsafe = False

    async def close(self):
        self._closing = True
        self.reset_session()
        # Shutdown detaches the local reader. Only the explicit cancel API sends interrupt.
        if self._active and not self._active.done():
            self._active.cancel()
        if self._worker:
            try:
                await asyncio.wait_for(self.drain(), timeout=15)
            except TimeoutError:
                if self._active:
                    self._active.cancel()
                await self.drain()


async def _forward_with_backoff(runtime, *, resume_read=False):
    """仅重试转发握手，绝不重放远程启动命令或重新申请实例。"""
    provider = runtime.provider
    epoch = getattr(runtime, "_generation", None)
    def identity():
        tokens = getattr(getattr(provider, "auth", None), "_tokens", None) or {}
        return (getattr(provider, "_generation", None), getattr(provider, "_owned_endpoint", None),
                tokens.get("subject") or tokens.get("email"), tokens.get("bound"))
    original = identity()
    for delay in (6, 15, None):
        if provider is not runtime.provider or epoch != getattr(runtime, "_generation", None) or identity() != original:
            raise RuntimeError("原实例已断开，已停止隧道重试。")
        try:
            return await provider.forward(8188)
        except ForwardRateLimited as exc:
            # Only already-submitted work warrants a bounded wait for a read.
            # Never launch an engine, resubmit a job or reconnect the VM here.
            if not resume_read or exc.seconds > 120 or delay is None:
                raise
            if hasattr(runtime, "hub"):
                await runtime.hub.log("WARN", "deploy",
                                      f"Google SSH 限流（HTTP 429），{exc.seconds} 秒后仅恢复读取原任务。")
            await asyncio.sleep(max(delay, exc.seconds))
        except Exception as exc:
            message = str(exc).lower()
            if (not delay or re.search(r"主机密钥|真实性|不一致|不符|已断开|已切换|安全|host[ _-]?key|identification|permission denied|fingerprint", message)
                    or re.search(r"\bhttp[= ]429\b", message)
                    or not re.search(r"\bws=timeout\b", message)):
                raise
            if hasattr(runtime, "hub"):
                await runtime.hub.log("WARN", "deploy", f"SSH 握手超时，{delay} 秒后在当前实例重试。")
            await asyncio.sleep(delay)


class _TunnelAdapter(EngineAdapter):
    STALL_SECONDS = 3 * 3600
    TOTAL_SECONDS = 12 * 3600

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
        self.vm_job = None
        self._session = self._session_id()

    def _session_id(self):
        provider = getattr(self.runtime, "provider", None)
        tokens = getattr(getattr(provider, "auth", None), "_tokens", None) or {}
        return (id(provider), getattr(self.runtime, "_generation", None),
                getattr(provider, "_generation", None), getattr(provider, "_owned_endpoint", None),
                tokens.get("subject") or tokens.get("email"), tokens.get("bound"))

    def check_session(self):
        if self._session != self._session_id():
            raise RuntimeError("账号或原实例已变化，已停止旧任务请求。")

    def _can_reconnect(self) -> bool:
        return self.transport is None or self._allow_test_reconnect

    def _make_http(self, port: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", transport=self.transport,
            timeout=httpx.Timeout(45, connect=4), trust_env=False, follow_redirects=False,
        )

    async def _reopen_tunnel(self, *, force: bool = False, resume_read: bool = False) -> None:
        """在 SSH 本地端口转发意外断开后重建转发并更新 HTTP 客户端。"""
        if not self._can_reconnect():
            return
        previous = self.http
        async with self._tunnel_lock:
            self.check_session()
            if previous is not self.http and self.http is not None:
                return
            provider = self.runtime.provider
            if force and hasattr(provider, "reset_forward"):
                await provider.reset_forward()
            new_port = await _forward_with_backoff(self.runtime, resume_read=resume_read)
            self.check_session()
            if force or new_port != self.port or self.http is None:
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
        storage = getattr(self.runtime, "studio_storage", None) or storage
        provider = self.runtime.provider
        # Prove a usable forward before spawning anything. A refused handshake
        # must not cause a remote launch/termination cycle on every click.
        epoch = getattr(self.runtime, "_generation", None)
        reuse = getattr(provider, "forward_alive", lambda port: False)(8188)
        self.port = await _forward_with_backoff(self.runtime)
        if reuse and hasattr(self.runtime, "hub"):
            await self.runtime.hub.log("INFO", "deploy", "已复用本实例经回环校验的 SSH 隧道，未新建握手。")
        if provider is not self.runtime.provider or epoch != getattr(self.runtime, "_generation", None):
            raise RuntimeError("原实例已断开，未启动引擎。")
        self.panel_drive = bool(getattr(self.runtime,"panel_drive",False))
        script = engine_remote.start(self.root, self.session, manifest, variant, storage, 8188,
                                     panel_drive=self.panel_drive, t4_trial=getattr(self,"t4_trial",False))
        response = await provider.run(script, timeout=60)
        match = re.search(r"^BC_START (\d+) (\d+)$", response, re.M)
        if not match:
            if "BC_PORT_BUSY" in response:
                raise RuntimeError("[PORT] 远端 8188 端口已被占用，未终止任何进程。")
            raise RuntimeError("未收到远端进程与显存基线。")
        self.pid, self.baseline = map(int, match.groups())
        try:
            self.http = self._make_http(self.port)

            async def repair_forward():
                if provider is not self.runtime.provider or epoch != getattr(self.runtime, "_generation", None):
                    raise RuntimeError("原实例已变化，停止重试。")
                if hasattr(provider, "reset_forward"):
                    # An engine warming up can refuse HTTP for minutes while
                    # the authenticated SSH connection itself remains healthy.
                    if not getattr(provider, "forward_alive", lambda port: False)(8188):
                        await provider.reset_forward()
                        self.port = await _forward_with_backoff(self.runtime)
                    await self.http.aclose()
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
                        if attempt in (15, 60) and self._can_reconnect():
                            await repair_forward()
                        await asyncio.sleep(1)
                else:
                    raise TimeoutError("引擎未就绪。")
            if not any(d["type"] == "cuda" and d["vram_total"] > 0 for d in devices):
                raise RuntimeError("引擎未识别 CUDA 设备。")
            try:
                await self.ready()
            except httpx.TransportError:
                if not self._can_reconnect():
                    raise
                await repair_forward()
                await self.ready()  # Only reads node capabilities. Never re-submit the launch.
            return self.port
        except TimeoutError as exc:
            try:
                await asyncio.shield(self._stop())
            finally:
                await self.aclose()
            raise RuntimeError("引擎启动或隧道就绪超时，未重新申请实例。") from exc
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
        await self._ensure_engine_link()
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

    async def _ensure_engine_link(self):
        """Only repair reads, never replay a prompt or reallocate a GPU."""
        provider = getattr(self.runtime, "provider", None)
        if not self._can_reconnect() or not hasattr(provider, "forward_alive"):
            return
        epoch = getattr(self.runtime, "_generation", None)
        for attempt in range(3):
            self.check_session()
            if provider is not self.runtime.provider or epoch != getattr(self.runtime, "_generation", None):
                raise RuntimeError("原实例已变化，已停止提交。")
            if provider.forward_alive(8188):
                try:
                    async with asyncio.timeout(10):
                        devices = (await self._get("/system_stats")).get("devices", [])
                    if not any(d.get("type") == "cuda" and d.get("vram_total", 0) > 0 for d in devices):
                        raise RuntimeError("当前引擎未识别 CUDA，未提交任务。")
                    if epoch != getattr(self.runtime, "_generation", None):
                        raise RuntimeError("原实例已变化，已停止提交。")
                    return
                except (httpx.TransportError, TimeoutError):
                    pass
            if not attempt:
                if hasattr(self.runtime, "hub"):
                    await self.runtime.hub.log("WARN", "deploy", "渲染通道中断，正在原实例恢复 SSH 转发，尚未提交任务。")
                await self._reopen_tunnel(force=not provider.forward_alive(8188))
            elif attempt == 1:
                await asyncio.sleep(2)
                await self._reopen_tunnel(force=True)
        raise RuntimeError("原实例 SSH 回环无法访问推理引擎，未提交任务。请检查部署日志。")

    async def submit_job(self, task_id, params):
        task = next(t for t in self.manifest["tasks"] if t["id"] == task_id)
        if not self.vm_job or any(f["type"] in ("image", "audio", "video") and params.get(f["key"])
                                  for f in task["inputs"]):
            await self._ensure_engine_link()
        data = await self.build_request(task, params)
        self.check_session()
        if self.transport is None:
            data["prompt_id"] = cloud_jobs.ticket(self.client_id) if isinstance(self, ComfyUIAdapter) else self.client_id
        if self.vm_job:
            ticket = await cloud_jobs.dispatch(self, self.vm_job, data)
            self._ticket[ticket] = task["outputType"]
            return ticket
        try:
            result = (await self._post("/prompt", data)).json()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500 and exc.response.status_code != 408:
                from .output_worker import rejection
                raise RemoteJobFailed(cloud_jobs.error_label(dict(code=exc.response.status_code,
                                      **rejection(exc.response.content[:65536])))) from None
            raise SubmissionUnconfirmed("提交结果未知，请核对远端队列，避免重复生成。") from exc
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise RuntimeError("未能连接渲染端口，本次未发出生成请求。请重试。") from exc
        except (httpx.TransportError, TimeoutError, ValueError) as exc:
            raise SubmissionUnconfirmed("提交结果未知，请核对远端队列，避免重复生成。") from exc
        ticket = result.get("prompt_id", "") if isinstance(result, dict) else ""
        if not isinstance(ticket, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", ticket):
            raise SubmissionUnconfirmed("引擎未返回有效任务 ID。")
        self._ticket[ticket] = task["outputType"]
        return ticket

    async def cancel_job(self, job_id):
        self.check_session()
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
            # A progressing long render must not time out at an arbitrary wall clock.
            clock = asyncio.get_running_loop().time
            started = clock()
            limit = started + self.TOTAL_SECONDS
            timer = None
            previous = started
            async with asyncio.timeout(min(self.STALL_SECONDS, self.TOTAL_SECONDS)) as timer:
                while True:
                    try:
                        advanced = getattr(self, "_last_steps", {}).get(job_id)
                        if advanced and advanced > previous and not timer.expired():
                            previous = advanced
                            timer.reschedule(min(limit, advanced + self.STALL_SECONDS))
                        self.check_session()
                        response = await self._get(f"/history/{job_id}")
                        self.check_session()
                        if consecutive_errors and progress:
                            await progress(5, "连接已恢复 · 正在跟踪原任务")
                        consecutive_errors = 0
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code not in (429, 502, 503, 504) or consecutive_errors >= 5:
                            raise
                        consecutive_errors += 1
                        from .ssh_transport import retry_seconds
                        delay = retry_seconds(exc.response.headers.get("Retry-After", "")) or 2 ** consecutive_errors
                        if delay > 120:
                            raise
                        if progress:
                            await progress(5, f"连接恢复中 · 等待 {delay} 秒后只读核对")
                        await asyncio.sleep(delay)
                        continue
                    except httpx.TransportError as exc:
                        self.check_session()
                        if not self._can_reconnect():
                            raise
                        consecutive_errors += 1
                        alive = getattr(self.runtime.provider, "forward_alive", lambda port: False)(8188)
                        if progress and consecutive_errors == 1:
                            await progress(5, "连接恢复中 · 只读取原任务，实例可能仍计费")
                        if consecutive_errors > 10:
                            raise
                        # A busy loopback and a stalled relay look alike. Allow slow samples,
                        # then compare with a short, read-only probe inside the original VM.
                        if alive and isinstance(exc, httpx.ReadTimeout) and consecutive_errors <= 6:
                            await asyncio.sleep(2)
                            continue
                        if alive and consecutive_errors == 1:
                            await asyncio.sleep(2)
                            continue
                        if self.pid is not None:
                            try:
                                async with asyncio.timeout(15):
                                    alive_out = await self.runtime.provider.run(engine_remote.probe(self.pid), timeout=12)
                            except Exception:
                                alive_out = ""
                            self.check_session()
                            if "BC_ALIVE 0" in alive_out:
                                raise RemoteJobFailed("原实例已确认推理引擎退出。")
                            if alive and "BC_BUSY" in alive_out:
                                await asyncio.sleep(8)
                                continue
                        if consecutive_errors > 2:
                            await asyncio.sleep(min(30, 2 ** (consecutive_errors - 1)))
                        await self._reopen_tunnel(force=(consecutive_errors >= 2), resume_read=True)
                        await asyncio.sleep(1.5)
                        continue
                    record = response.get(job_id)
                    if record:
                        status = record.get("status", {})
                        if status.get("status_str") in {"error", "cancelled", "failed"}:
                            raise RemoteJobFailed("远端任务失败或中断。请核对模型、显存以及锁定版本。")
                        if status.get("completed") is True or status.get("status_str") == "success":
                            return self._artifact(record["outputs"], kind)
                    elapsed = clock() - started
                    await asyncio.sleep(5 if elapsed > 600 else 2 if elapsed > 60 else 0.7)
        except TimeoutError:
            if timer is None or not timer.expired():
                raise
            raise TimeoutError("已达到连续 3 小时无新采样或 12 小时总时限，请核对远端进度和计费。") from None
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
                self.check_session()
                async with self.http.stream("GET", "/view", params=params, headers={"Accept-Encoding": "identity"}) as resp:
                    resp.raise_for_status()
                    if resp.headers.get("content-type", "").lower().startswith(("text/", "application/json")):
                        raise RuntimeError("引擎返回了错误信息而非成品。")
                    size = 0
                    expected = resp.headers.get("content-length")
                    with target.open("wb") as out:
                        async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                            self.check_session()
                            size += out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    if not size or (expected is not None and size != int(expected)):
                        raise RuntimeError("回传未完成，文件字节不匹配。")
                    return
            except httpx.TransportError:
                if attempt == 0 and self._can_reconnect():
                    await self._reopen_tunnel(force=True, resume_read=True)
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

    async def build_request(self, task, params):
        data = await super().build_request(task, dict(params))
        if self.manifest["id"] == "cosyvoice-2" and params.get("refAudio"):
            import base64
            import io
            import wave
            path = Path(data["params"].pop("refAudio"))
            if (not path.is_absolute() or path.is_symlink() or path.suffix.lower() != ".wav"
                    or not path.is_file() or path.stat().st_size > 5 * 1024 * 1024):
                raise ValueError("参考音频需为本机 5 MiB 以内的 PCM WAV。")
            audio = path.read_bytes()
            try:
                with wave.open(io.BytesIO(audio)) as wav:
                    if (wav.getframerate() < 16000 or wav.getnchannels() not in (1, 2)
                            or not 3 <= wav.getnframes() / wav.getframerate() <= 20):
                        raise ValueError("参考 WAV 需为 3–20 秒、至少 16 kHz、单声道或立体声。")
            except (EOFError, wave.Error):
                raise ValueError("请提供有效的 PCM WAV 音频。") from None
            data["params"]["referenceWav"] = base64.b64encode(audio).decode("ascii")
        return data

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
            if field["type"] not in ("image", "audio", "video") or not bound.get(field["key"]):
                continue
            source = Path(bound[field["key"]]).expanduser()
            suffix = source.suffix.lower()
            if (not source.is_absolute() or source.is_symlink() or not source.is_file()
                    or suffix not in EXTENSIONS[field["type"]] or source.stat().st_size > 128 << 20):
                raise ValueError("请输入有效的本地图片、视频或音频文件绝对路径（上限 128 MiB）。")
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
        self.check_session()
        if self.vm_job:
            await cloud_jobs.cancel(self, job_id)
            self._ticket.pop(job_id, None)
            return
        await self._post("/queue", {"delete": [job_id]})
        await super().cancel_job(job_id)

    async def _watch(self, job_id, progress):
        import json
        from websockets.asyncio.client import connect
        from websockets.exceptions import WebSocketException

        last_step = 0
        first_sample = None
        if not hasattr(self, "_last_steps"):
            self._last_steps = {}
        while self.port is not None:
            if self.vm_job and not self.runtime.provider.forward_alive(8188):
                return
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
                                if not (last_step < val <= mx):
                                    continue
                                last_step = val
                                now = asyncio.get_running_loop().time()
                                self._last_steps[job_id] = now
                                if first_sample is None:
                                    first_sample = (now, val)
                                elapsed, steps = now - first_sample[0], val - first_sample[1]
                                eta = round(elapsed * (mx - val) / steps) if steps and elapsed > 0 else None
                                label = f"正在采样第 {val}/{mx} 步"
                                if eta:
                                    label += f" · {elapsed / steps:.1f} 秒/步"
                                await progress(min(92, 18 + 74 * val / mx), label, eta)
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError, WebSocketException, TimeoutError):
                if self.port is None:
                    return
                await asyncio.sleep(1.5)

    async def wait_result(self, job_id, progress):
        watcher = asyncio.create_task(self._watch(job_id, progress)) if self.transport is None else None
        try:
            if self.vm_job:
                return await cloud_jobs.wait(self, self.vm_job, progress)
            return await super().wait_result(job_id, progress)
        finally:
            self._ticket.pop(job_id, None)
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                getattr(self, "_last_steps", {}).pop(job_id, None)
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
        if manifest["id"] == "cosyvoice-2":
            required = {"llm.pt", "flow.pt", "hift.pt", "cosyvoice2.yaml", "campplus.onnx", "speech_tokenizer_v2.onnx", "CosyVoice-BlankEN/model.safetensors"}
            paths = {f["driveRelativePath"].removeprefix("cosyvoice-2/fp16/") for f in variant["files"]}
            if not required <= paths or variant["id"] != "fp16":
                raise ValueError("CosyVoice 2 零样本配方缺少必需文件。")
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
        self.t4_trial = False
        if status["vramTotalGb"] < variant["minVramGb"]:
            cfg = self.config if isinstance(self.config, dict) else self.config.get()
            self.t4_trial = h3_trial(manifest, variant, status, cfg if isinstance(cfg, dict) else cfg.model_dump())
        if status["vramTotalGb"] < variant["minVramGb"] and not self.t4_trial:
            raise RuntimeError("实例显存低于配方最低要求。")
        adapter_type = {
            "comfyui": ComfyUIAdapter, "custom": NativePythonAdapter, "diffusers": NativePythonAdapter
        }[manifest["pinnedEnv"]["engine"]]
        adapter = adapter_type(self.runtime, self.config, transport=self.transport)
        adapter.t4_trial = self.t4_trial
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
