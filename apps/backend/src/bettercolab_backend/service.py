"""Backend orchestration independent of HTTP, providers, and the desktop renderer."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from time import monotonic
from typing import Any

_STAGES = (
    ("auth", "Google 授权"), ("instance", "Colab 实例"), ("drive", "挂载 Drive"),
    ("verify", "权重校验"), ("deploy", "安装锁定环境"), ("tunnel", "启动引擎与本地转发"),
)


def _dict(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    return dict(value)


def _require_staged_pins(manifest: dict, variant: dict) -> None:
    """Template metadata is visible even when it must not trigger cloud mutations."""
    if manifest.get("recipeStatus") != "template_needs_pin":
        # Legacy manifests are optional-status and still go through pinned Git and Manifest Gate.
        return
    environment = manifest["pinnedEnv"]
    commits = [environment["engineCommit"], *(n["commit"] for n in environment.get("customNodes", []))]
    if not all(re.fullmatch(r"[a-fA-F0-9]{40}", commit) for commit in commits):
        raise ValueError("示例配方尚未解析完整 Git 提交；先生成锁定的候选目录。")
    for entry in variant["files"]:
        u = urlsplit(entry["downloadUrl"])
        if (u.scheme != "https" or u.netloc != "huggingface.co" or u.query or u.fragment
                or not re.search(r"/resolve/[a-fA-F0-9]{40}/[^/]", u.path)):
            raise ValueError("示例配方权重尚未锁定不可变文件版本；先核验 Hugging Face 文件。")


class MaintenanceConflict(RuntimeError):
    """An active runtime operation must finish before changing its files or settings."""


class BetterColabService:
    """One cloud mutation or active generation at a time in this sidecar."""

    def __init__(self, runtime, config, recipes, hub, auth=None, *,
                 deployer=None, engine=None, jobs=None, gallery=None):
        from .deployer import Deployer
        from .gallery_manager import GalleryManager
        from .inference_engine import JobManager

        self.runtime = runtime
        self.config = config
        self.recipes = recipes
        self.hub = hub
        self.auth = auth
        self.deployer = deployer if deployer is not None else Deployer(
            runtime, hub, models_dir=self._settings()["driveModelsRoot"]
        )
        if engine is None:
            from .inference_engine import InferenceEngine

            engine = InferenceEngine(runtime, config)
        self.engine = engine
        self._gallery = gallery if gallery is not None else GalleryManager(getattr(config,"state_dir",None), auth)
        self.jobs = jobs if jobs is not None else JobManager(self.engine, self._gallery, hub)
        self._pipeline: dict[str, Any] = {}
        self._reset()
        self._checks: dict[str, dict[str, dict]] = {}
        self._operation_lock = asyncio.Lock()
        self._background: asyncio.Task | None = None
        self._closed = False
        self._observer = None
        self.panel_task = None
        self.panel = None
        if hasattr(runtime, "add_disconnect_callback"):
            runtime.add_disconnect_callback(self._on_disconnect)

    async def _on_disconnect(self):
        task = getattr(self, "panel_task", None)
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._reset()
        await self._emit_pipeline()
        self.panel = None
        self.runtime.studio_storage = None
        self.runtime.panel_busy = None
        self._checks.clear()
        if hasattr(self.jobs, "reset_session"):
            self.jobs.reset_session()
            await self.jobs._notify()
        await self.engine.aclose()
        if hasattr(self.jobs, "recovery"):
            self.jobs.recovery = ""

    def _settings(self):
        return _dict(self.config.get())

    @contextmanager
    def _active(self):
        self.runtime.begin_activity()
        try:
            yield
        finally:
            self.runtime.end_activity()

    def _configure_root(self):
        self.deployer.models_dir = self._settings()["driveModelsRoot"]
        if hasattr(self.deployer, "cache_on_ssd"):
            self.deployer.cache_on_ssd = self._settings().get("cacheWeightsOnSsd", False)

    def _reset(self, model_id=None, variant_id=None):
        self._pipeline = {
            "overallStatus": "running" if model_id is not None else "idle",
            "stages": [{"id": key, "label": label, "status": "pending"} for key, label in _STAGES],
        }
        if model_id is not None:
            self._pipeline.update(targetModelId=model_id, targetVariantId=variant_id)

    def status(self):
        return deepcopy(self._pipeline)

    async def _emit_pipeline(self):
        await self.hub.publish("pipeline.update", self.status())

    async def _stage(self, key, status, message=None, started=None):
        for stage in self._pipeline["stages"]:
            if stage["id"] == key:
                stage["status"] = status
                stage.pop("message", None)
                if message:
                    stage["message"] = message
                if started is not None:
                    stage["durationMs"] = max(0, int((monotonic() - started) * 1000))
                break
        await self._emit_pipeline()

    async def _error(self, key, exc):
        self._pipeline["overallStatus"] = "error"
        from .ws_hub import sanitize_log
        await self._stage(key, "error", sanitize_log(str(exc))[:240] or "操作失败，见运行日志。")
        await self.hub.log("ERROR", "pipeline", f"{key}: {exc}")

    def _guard(self, *, enqueue=False, retry=False):
        if getattr(self,"panel",None):
            raise MaintenanceConflict("请先在专业模式关闭原生面板会话，实例会保留。")
        if self._closed:
            raise RuntimeError("服务已停止。")
        if self._background is not None and not self._background.done():
            raise RuntimeError("已有部署或下载操作正在进行。")
        if retry and self.jobs.paused and not (self.jobs._running or self.jobs.releasing or self.jobs._finishing):
            return
        if not enqueue and self.jobs.busy:
            raise RuntimeError("仍有生成任务在运行，请先等待或取消。")

    def _check_deploy_cooldown(self, model_id, variant_id):
        if self.engine.current == (model_id, variant_id):
            return
        provider = getattr(self.runtime, "provider", None)
        check = getattr(provider, "check_forward_limit", None)
        if check and not provider.forward_alive(8188):
            check()

    def _remember(self, report):
        report = _dict(report)
        self._checks.setdefault(report["modelId"], {})[report["variantId"]] = deepcopy(report)
        return report

    def cached_verifications(self, model_id):
        return deepcopy(self._checks.get(model_id, {}))

    async def patch_config(self, changes):
        if changes.model_fields_set == {"idleTimeoutMinutes"} and changes.idleTimeoutMinutes is not None:
            # 变更时从现在重新计算，运行中活动计数仍优先。
            result = self.config.patch(changes)
            self.runtime.touch()
            return result
        async with self._operation_lock:
            self._guard()
            if changes.networkProxyUrl is not None and changes.networkProxyUrl != self.config.get().networkProxyUrl:
                if (_dict(await self.runtime.status())["state"] != "disconnected"
                        or getattr(self.auth, "login_pending", False)):
                    raise MaintenanceConflict("请先断开 Colab 或取消正在进行的登录，再更换代理。")
            old_root = self.config.get().driveModelsRoot
            if (changes.driveModelsRoot and changes.driveModelsRoot != old_root
                    and self.engine.current is not None):
                raise MaintenanceConflict("已加载模型时不能更换权重目录。")
            result = self.config.patch(changes)
            if getattr(self.config, "path", Path()).name == "preferences.json":
                await self.hub.log("INFO", "config", f"个人设置已保存至 {self.config.path}")
            if old_root != result.driveModelsRoot:
                self._checks.clear()
            return result

    async def _check(self, manifest, variant):
        return self._remember(await self.deployer.verify(manifest, variant))

    async def verify(self, model_id, variant_id):
        manifest, variant = self.recipes.variant(model_id, variant_id)
        async with self._operation_lock:
            self._guard()
            if _dict(await self.runtime.status())["state"] != "connected":
                raise MaintenanceConflict("请先等待 Colab 实例完成连接与 Drive 挂载后再校验权重。")
            self._configure_root()
            with self._active():
                return await self._check(manifest, variant)

    def _maintenance_guard(self):
        try:
            self._guard()
        except RuntimeError as exc:
            raise MaintenanceConflict(str(exc)) from exc

    async def maintenance(self, action):
        from .cleanup import cleanup_config_temps
        async with self._operation_lock:
            self._maintenance_guard()
            stats = {"deletedFiles": 0, "freedBytes": 0}
            if action == "reset_config":
                state = _dict(await self.runtime.status())
                if state["state"] != "disconnected" or getattr(self.auth, "login_pending", False):
                    raise MaintenanceConflict("请先断开实例或取消登录，再重置本地配置。")
                cfg = await asyncio.to_thread(self.config.reset)
            else:
                cfg = self.config.get()
                stats = await asyncio.to_thread(cleanup_config_temps, self.config.state_dir, cfg.localOutputDir)
                self.hub.clear_log_cache()
            self._checks.clear()
            return {**stats, "config": _dict(cfg)}

    async def uninstall(self, model_id, selection):
        from .cleanup import cleanup_weights
        from .weight_verifier import verify_weights
        variant_id = selection.variantId
        manifest, variant = self.recipes.variant(model_id, variant_id)
        async with self._operation_lock:
            self._maintenance_guard()
            cfg = self.config.get()
            local_root = self.config.state_dir / "models"
            protected = [Path(cfg.localOutputDir).expanduser().resolve()]
            status = _dict(await self.runtime.status())
            if (self.engine.current == (model_id, variant_id)
                    or (status.get("activeModelId") == model_id and
                        status.get("activeVariantId") in {None, variant_id})):
                raise MaintenanceConflict("该模型仍占用显存，请先切换模型或断开实例。")
            local = selection.scope in {"local", "both"}
            remote = selection.scope in {"drive", "both"}
            if remote and status["state"] != "connected":
                raise MaintenanceConflict("清理 Drive 前请先连接已挂载 Drive 的 Colab 实例。")
            result = {"deletedFiles": 0, "freedBytes": 0}
            self._configure_root()
            with self._active():
                # Preflight local paths before touching either store. Fail closed on links/overlap.
                if local:
                    await asyncio.to_thread(cleanup_weights, local_root, manifest, variant,
                                            False, protected, True)
                if remote:
                    self._checks.get(model_id, {}).pop(variant_id, None)
                    # localOutputDir may itself refer to a mounted Drive path on this device.
                    remote_protected = [cfg.localOutputDir] if cfg.localOutputDir.startswith("/content/drive/") else []
                    result = await self.deployer.uninstall(manifest, variant, selection.cleanResidualsOnly,
                                                           protected=remote_protected)
                if local:
                    local_stats = await asyncio.to_thread(cleanup_weights, local_root, manifest, variant,
                                                          selection.cleanResidualsOnly, protected)
                    for field in result:
                        result[field] += local_stats[field]
                if remote:
                    report = await self._check(manifest, variant)
                    await self.runtime.sample_once()
                else:
                    # This is a local-cache report; it cannot satisfy a future Drive deployment gate.
                    report = await asyncio.to_thread(verify_weights, local_root, manifest, variant)
                result.update(verifyReport=report, colabStatus=_dict(await self.runtime.status()))
                await self.hub.publish("model.uninstalled", {
                    "modelId": model_id, **selection.model_dump(), **result,
                })
                return result

    async def download(self, model_id, variant_id, *, resume=False, backup_local=False):
        manifest, variant = self.recipes.variant(model_id, variant_id)
        _require_staged_pins(manifest, variant)
        async with self._operation_lock:
            self._guard()
            self._configure_root()
            self._checks.get(model_id, {}).pop(variant_id, None)
            self.runtime.begin_activity()
            self._background = asyncio.create_task(
                self._download(manifest, variant, resume, backup_local), name="bettercolab-download"
            )

    async def _download(self, manifest, variant, resume, backup_local):
        report = None
        try:
            report = self._remember(await self.deployer.download(manifest, variant, resume=resume, broadcast=False))
            if backup_local and report["passed"]:
                from .mirror import mirror_verified
                cfg = self.config.get()
                await mirror_verified(self.runtime.provider, self.config.state_dir / "models",
                                      cfg.localOutputDir, cfg.driveModelsRoot, manifest, variant)
                await self.hub.log("INFO", "download", "Drive 权重已校验，本地备份已完成。")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.hub.log("ERROR", "download", str(exc))
        finally:
            self.runtime.end_activity()
        # An automatic deploy on verify.result must observe an idle download worker.
        if report is not None:
            if self._background is asyncio.current_task():
                self._background = None
            await self.hub.publish("verify.result", report)

    async def _ready_to_verify(self):
        if self.auth is not None:
            status = _dict(await self.auth.status())
            if not status["authenticated"]:
                raise RuntimeError("请先在 BetterColab 完成 Google OAuth 授权。")
        await self._stage("auth", "done")
        t = monotonic()
        await self._stage("instance", "running")
        state = _dict(await self.runtime.status())
        if state["state"] != "connected":
            tier = self._settings()["preferredGpuTier"]
            state = _dict(await self.runtime.connect(tier, tier != "T4"))
        if state["state"] != "connected":
            raise RuntimeError("Colab 实例尚未可用；未进入模型部署。")
        await self._stage("instance", "done", started=t)
        if self.auth is not None:
            status = _dict(await self.auth.status())
            if status.get("driveMounted") is False:
                raise RuntimeError("Google Drive 未完成挂载。")
        await self._stage("drive", "done")

    def _easy_source(self, source, manifest):
        from .deployer import FAST_ROOT
        self._configure_root()
        if source == "hf":
            if not any(t["outputType"] in ("image", "video") for t in manifest["tasks"]):
                raise ValueError("直拉仅用于图像和视频。")
            self.deployer.models_dir = FAST_ROOT
            self.deployer.cache_on_ssd = False

    def _same_engine(self, target, source):
        return (self.engine.current == target and getattr(self.runtime, "loaded_source", "drive") == source
                and not getattr(getattr(self.engine, "_adapter", None), "panel_drive", False))

    async def _target_check(self, manifest, variant, source, *, download=False):
        if source == "drive":
            return await self._check(manifest, variant)
        if download:
            await self._stage("verify", "running", "Hugging Face 直拉 · 仅补齐实例 SSD 缺失文件")
            result = await self.deployer.download(manifest, variant, resume=True, broadcast=False)
        else:
            result = await self.deployer.verify(manifest, variant)
        if not result["passed"]:
            raise RuntimeError("Hugging Face 实例权重未通过校验，可重试续传。未切换至 Drive。")
        return result

    async def _prepare_install(self, target, source):
        if self._same_engine(target, source):
            return False
        # The installer atomically swaps this variant's environment symlink.
        if self.engine.current == target:
            await self.engine.unload_current()
            self.runtime.set_active(None, None)
        return True

    async def start(self, model_id, variant_id, *, source="drive"):
        """Return a raw failed VerifyReport before accepting a background install."""
        manifest, variant = self.recipes.variant(model_id, variant_id)
        _require_staged_pins(manifest, variant)
        async with self._operation_lock:
            self._guard()
            self._check_deploy_cooldown(model_id, variant_id)
            preflight = getattr(self.engine, "preflight", None)
            if preflight is not None:
                preflight(manifest, variant)
            self._easy_source(source, manifest)
            self._reset(model_id, variant_id)
            await self._stage("auth", "running")
            stage = "auth"
            self.runtime.begin_activity()
            transferred = False
            try:
                await self._ready_to_verify()
                stage = "instance"
                if manifest["id"] == "minimax-h3":
                    from .inference_engine import h3_trial
                    state = _dict(await self.runtime.status())
                    if (0 < state.get("vramTotalGb", 0) < variant["minVramGb"]
                            and not h3_trial(manifest, variant, state, self._settings())):
                        raise ValueError("当前显存不足。T4 仅可手动启用 H3 INT8 低显存实验。")
                stage = "verify"
                started = monotonic()
                await self._stage(stage, "running")
                report = await self._target_check(manifest, variant, source, download=True)
                if not report["passed"]:
                    self._pipeline["overallStatus"] = "blocked"
                    await self._stage(stage, "blocked", "权重未通过严格校验。", started)
                    return report
                await self._stage(stage, "done", started=started)
                if preflight is not None:
                    preflight(manifest, variant)
                self._background = asyncio.create_task(self._deploy(manifest, variant, source), name="bettercolab-deploy")
                transferred = True
                return None
            except Exception as exc:
                current = next((s["id"] for s in self._pipeline["stages"] if s["status"] == "running"), stage)
                await self._error(current, exc)
                raise
            finally:
                if not transferred:
                    self._configure_root()
                    self.runtime.end_activity()

    async def _deploy(self, manifest, variant, source="drive"):
        from .deployer import GateError

        stage = "deploy"
        try:
            started = monotonic()
            await self._stage(stage, "running")
            need_install = await self._prepare_install((manifest["id"], variant["id"]), source)
            reused = need_install and await self.deployer.install(manifest, variant, skip_pre_scan=True)
            if need_install and not reused:
                await self._stage(stage, "running", "安装完成，正在复核目标权重")
                report = await self._target_check(manifest, variant, source)
                if not report["passed"]:
                    raise GateError(report)
            await self._stage(stage, "done", "已复用锁定环境" if reused else "环境已通过核验", started)
            stage = "tunnel"
            started = monotonic()
            await self._stage(stage, "running", "等待引擎、CUDA 与 SSH 端口就绪")
            await self._load(manifest, variant)
            self._pipeline["overallStatus"] = "ready"
            await self._stage(stage, "done", started=started)
        except GateError as exc:
            if source == "drive":
                self._remember(exc.report)
            self._pipeline["overallStatus"] = "blocked"
            await self._stage(stage, "blocked", "权重状态已变化，未继续部署或加载。")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._error(stage, exc)
        finally:
            self._configure_root()
            self.runtime.end_activity()

    async def _load(self, manifest, variant):
        target = (manifest["id"], variant["id"])
        if self.engine.current == target:
            return
        self._check_deploy_cooldown(*target)
        if self.engine.current is not None:
            await self.engine.unload_current()
            self.runtime.set_active(None, None)
        from .deployer import FAST_ROOT
        self.runtime.studio_storage = self.deployer.models_dir
        try:
            await self.engine.load_model(manifest, variant)
        finally:
            self.runtime.studio_storage = None
        self.runtime.loaded_source = "hf" if self.deployer.models_dir == FAST_ROOT else "drive"
        self.runtime.set_active(*target, self.engine.port)
        await self.hub.publish("model.switched", {"modelId": target[0], "variantId": target[1]})

    async def cloud_unload(self):
        async with self._operation_lock:
            self._guard()
            with self._active():
                state = _dict(await self.runtime.status())
                if (state["state"] != "connected" or not self.engine.current
                        or getattr(self.jobs, "_unsafe", False) or getattr(self.jobs, "recovery", "")):
                    raise MaintenanceConflict("请确认实例在线且无待恢复的任务。")
                await self.engine.unload_current()
                self.runtime.set_active(None, None)
                self._reset()
                await self._emit_pipeline()

    async def cloud_run(self, script):
        async with self._operation_lock:
            self._guard()
            if self.engine.current is not None:
                raise MaintenanceConflict("当前实例已加载创作模型，请使用仅连接的空闲实例。")
            with self._active():
                state = _dict(await self.runtime.status())
                if state["state"] != "connected" or state.get("activeModelId"):
                    raise MaintenanceConflict("请先仅连接 Colab，未自动申请算力。")
                return await self.runtime.provider.run(script, timeout=7200)

    async def switch(self, model_id, variant_id, *, source="drive"):
        """Verify target even when already loaded. Reject invalid target before unloading."""
        from .deployer import GateError

        manifest, variant = self.recipes.variant(model_id, variant_id)
        _require_staged_pins(manifest, variant)
        async with self._operation_lock:
            self._guard()
            self._check_deploy_cooldown(model_id, variant_id)
            self._configure_root()
            with self._active():
                state = _dict(await self.runtime.status())
                if state["state"] != "connected":
                    raise RuntimeError("请先连接现有运行时。")
                from .inference_engine import h3_trial
                if (0 < state.get("vramTotalGb", 0) < variant["minVramGb"]
                        and not h3_trial(manifest, variant, state, self._settings())):
                    raise ValueError("当前显存不足，保留原模型。T4 可尝试 Wan 2.1 1.3B。")
                self._reset(model_id, variant_id)
                for row in self._pipeline["stages"][:3]:
                    row.update(status="done", message="沿用当前已连接实例")
                stage = "verify"
                try:
                    self._easy_source(source, manifest)
                    await self._stage(stage, "running", "核验目标权重，保留原模型")
                    verdict = await self._target_check(manifest, variant, source, download=True)
                    if not verdict["passed"]:
                        raise GateError(verdict)
                    preflight = getattr(self.engine, "preflight", None)
                    if preflight is not None:
                        preflight(manifest, variant)
                    await self._stage(stage, "done")
                    stage = "deploy"
                    await self._stage(stage, "running", "检查可复用环境并安装缺少的依赖")
                    if await self._prepare_install((model_id, variant_id), source):
                        reused = await self.deployer.install(manifest, variant, skip_pre_scan=True)
                        if not reused:
                            await self._stage(stage, "running", "安装完成，正在复核目标权重")
                            verdict = await self._target_check(manifest, variant, source)
                            if not verdict["passed"]:
                                raise GateError(verdict)
                    await self._stage(stage, "done")
                    stage = "tunnel"
                    await self._stage(stage, "running", "释放原模型显存，启动目标引擎并核验隧道")
                    await self._load(manifest, variant)
                    self._pipeline["overallStatus"] = "ready"
                    await self._stage(stage, "done")
                    return None
                except GateError as exc:
                    self._pipeline["overallStatus"] = "blocked"
                    await self._stage(stage, "blocked", "目标权重未通过校验，未卸载原模型。")
                    if source == "hf":
                        raise RuntimeError("SSD 权重发生变化，请重试直拉。") from exc
                    return self._remember(exc.report)
                except Exception as exc:
                    await self._error(stage, exc)
                    raise
                finally:
                    self._configure_root()

    def exports(self):
        root = self._settings()["localOutputDir"]
        gallery = self._gallery
        gallery.restore(root)
        current = gallery.account()
        pending = [
            dict(id=j.id, modelId=j.modelId, drive=bool(j.driveBackupPath), createdAt=j.createdAt,
                 path=j.driveBackupPath or "", cloud=j.cloudState or "")
            for owner,j,_,adapter in list(gallery.pending.values()) if owner == current and
            (j.driveBackupPath or adapter is not None and adapter is getattr(self.engine,"_adapter",self.engine))
            and j.status != "completed"]
        for path in self._records():
            old = self._recorded(path)
            if not old or old[0].id in {p["id"] for p in pending}:
                continue
            job, record = old
            if (self.jobs._running and self.jobs._running.id == job.id) or (
                    path.name != "active-comfy.json" and not record.get("backup")):
                continue
            pending.append(dict(id=job.id, modelId=job.modelId, drive=False, createdAt=job.createdAt,
                                path="", cloud="unknown" if record.get("backup") else "off"))
        return dict(**gallery.probe(root), pending=pending)

    async def redownload(self, key):
        import json
        from .gallery_manager import DriveDownload, Artifact
        async with self._operation_lock:
            self._guard(retry=True)
            root = self._settings()["localOutputDir"]
            gallery = self._gallery
            gallery.restore(root)
            record = gallery.pending.get(key)
            if _dict(await self.runtime.status())["state"] != "connected":
                await self.resume_observation()
                raise ValueError("请核对上次任务进度。如实例已释放，请先连接原账号并挂载 Drive。不会自动申请实例。")
            if not record or record[0] != gallery.account():
                for saved_path in self._records():
                    old = self._recorded(saved_path)
                    if old and old[0].id == key:
                        break
                else:
                    raise ValueError("未找到本账号的待下载任务。")
                from . import delivery
                job, raw = old
                adapter = getattr(self.engine, "_adapter", None)
                provider = self.runtime.provider
                if (adapter and provider._owned_endpoint == raw["endpoint"]
                        and self.engine.current == (job.modelId, job.variantId)
                        and adapter.session == raw.get("session")):
                    adapter.check_session()
                    ticket = job.remoteId or raw["ticket"]
                    if not re.fullmatch("[a-zA-Z0-9_-]{1,160}", ticket):
                        raise ValueError("无效的任务编号。")
                    if raw.get("vm_worker"):
                        from . import cloud_jobs
                        from .inference_engine import RemoteJobFailed
                        try:
                            _, artifact = await cloud_jobs.read(adapter, job)
                        except RemoteJobFailed as exc:
                            job.status, job.errorMessage = "failed", str(exc)
                            job.cloudState = "failed" if raw.get("backup") else "off"
                            saved_path.unlink(missing_ok=True)
                            self.jobs.recovery = ""
                            self.jobs.jobs[key] = job
                            await self.jobs._notify()
                            raise
                        if not artifact:
                            raise RuntimeError("原任务仍在执行，未重复提交。")
                    elif raw.get("backup"):
                        try:
                            await delivery.read_drive(provider, job)
                        except Exception:
                            adapter.check_session()
                    if not job.driveBackupPath and not raw.get("vm_worker"):
                        import httpx
                        if not provider.forward_alive(8188):
                            await adapter._reopen_tunnel(resume_read=True)
                        if not job.remoteId and raw.get("backup"):
                            ticket = (await delivery.read_live(adapter, job))["ticket"]
                        try:
                            history = await adapter._get("/history/" + ticket)
                        except httpx.TransportError:
                            await adapter._reopen_tunnel(force=True, resume_read=True)
                            history = await adapter._get("/history/" + ticket)
                        result = history.get(ticket, {})
                        status = result.get("status", {})
                        if status.get("status_str") in ("error","failed","cancelled"):
                            saved_path.unlink(missing_ok=True)
                            self.jobs.recovery = ""
                            job.status = "failed"
                            job.errorMessage = "已确认原任务在远端终止。"
                            self.jobs.jobs[key] = job
                            await self.jobs._notify()
                            raise RuntimeError(job.errorMessage)
                        if not status.get("completed"):
                            raise RuntimeError("尚无已完成的原任务，请核对远端队列和计费。")
                        artifact = adapter._artifact(result["outputs"], job.outputType)
                        if raw.get("backup"):
                            await delivery.confirm(adapter, job, ticket, self.hub)
                elif raw.get("backup"):
                    await delivery.read_drive(provider, job)
                else:
                    raise ValueError("请核对原实例，本任务未开启备份。")
            else:
                _,job,artifact,adapter = record
            manifest,_ = self.recipes.variant(job.modelId,job.variantId)
            if job.driveBackupPath:
                engine = DriveDownload(self.runtime.provider,job.driveBackupPath)
                artifact = Artifact(job.driveBackupPath.split("/")[-1],job.driveBackupPath)
            elif adapter is not None and adapter is getattr(self.engine,"_adapter",self.engine):
                engine = self.engine
            else:
                raise ValueError("原实例上的成品已不可访问。")
            with self._active():
                item = await gallery.save(engine,artifact,job,manifest,root,False,self.hub)
            job.status,job.progress,job.stepLabel,job.errorMessage = "completed",100,"重新下载成功",None
            self.jobs.jobs[key] = job
            for path in self._records():
                old = self._recorded(path)
                if old and old[0].id == key:
                    path.unlink(missing_ok=True)
                    if path.name == "active-comfy.json":
                        self.jobs.recovery = ""
            await self.jobs._notify()
            await self.hub.publish("job.completed",{"jobId":key,"localOutputPath":item.localPath})
            return {"localPath":item.localPath}

    def list_jobs(self):
        return deepcopy(list(self.jobs.jobs.values()))

    async def submit(self, modelId, variantId, taskId, params, backupToDrive=None, **options):
        manifest, variant = self.recipes.variant(modelId, variantId)
        async with self._operation_lock:
            self._guard(enqueue=True)
            runtime = _dict(await self.runtime.status())
            if runtime["state"] != "connected":
                raise RuntimeError("未连接 Colab GPU。")
            if self.engine.current != (modelId, variantId):
                raise RuntimeError("请先部署或切换到对应模型。")
            if not self.jobs._running:
                self._reserve_session()
            # Persistent user opt-out always wins over a per-job request.
            config = self.config.get()
            backup = bool(_dict(config)["backupToDrive"] and backupToDrive is not False)
            if hasattr(self._gallery, "probe"):
                dest = await asyncio.to_thread(self._gallery.probe, _dict(config)["localOutputDir"])
                if not dest["path"] and not backup:
                    raise ValueError("成品目录与备用目录不可写，未提交。请选择可写目录或启用 Drive 备份。")
                if dest["errors"]:
                    await self.hub.log("WARN","gallery","输出预检：" + "；".join(dest["errors"]) +
                                       ("，备用目录 " + dest["path"] if dest["path"] else "，仅可先存 Drive。"))
            self.runtime.touch()
            return await self.jobs.submit(manifest, variant, taskId, params, config, backup_to_drive=backup, **options)

    async def cancel(self, jobId):
        await self.jobs.cancel(jobId)

    def gallery(self):
        return self._gallery.list_items(self._settings()["localOutputDir"])

    def _receipt(self):
        state = getattr(self.config, "state_dir", None)
        if not state:
            return None
        from .config import work_dirs
        paths = [root / "active-comfy.json" for root in work_dirs(state)]
        return next((path for path in paths if path.is_file()), paths[0])

    def _records(self):
        from .config import work_dirs
        state = getattr(self.config, "state_dir", None)
        if state:
            for folder in work_dirs(state):
                yield folder / "active-comfy.json"
                yield from folder.glob("review-*.json")

    def _reserve_session(self):
        path = self._receipt()
        if not path or not path.is_file():
            return
        old = self._recorded(path)
        # Only a successfully owned, different instance can retire a previous record.
        endpoint = getattr(getattr(self.runtime, "provider", None), "_owned_endpoint", None)
        if not old or not endpoint or old[1]["endpoint"] == endpoint:
            raise RuntimeError("请先核对原任务并取回成品。")
        dest = path.with_name("review-" + old[0].id + ".json")
        if dest.exists():
            raise RuntimeError("存在同编号的任务记录，请先核对。")
        path.rename(dest)

    def _recorded(self, path):
        import json
        from .models import GenerationJob
        if path and path.is_file() and not path.is_symlink() and path.stat().st_size <= 4 << 20:
            try:
                raw = json.loads(path.read_bytes())
                if raw["account"] == self._gallery.account() and raw["account"]:
                    job = GenerationJob.model_validate(raw["job"])
                    if (re.fullmatch("[a-f0-9]{32}", job.id) and raw.get("endpoint")
                            and re.fullmatch("[a-zA-Z0-9_-]{1,160}", raw.get("ticket", ""))):
                        return job, raw
            except (OSError, KeyError, TypeError, ValueError):
                pass
        return None

    async def start_up(self):
        self._closed = False
        path = self._receipt()
        if path and path.is_file():
            self.jobs.recovery = "检测到未完成的任务记录。绑定原账号后会自动核对进度，原实例仍可能计费。"

    async def resume_observation(self):
        from .recovery import recover
        path = self._receipt()
        if (self._closed or not path or not path.is_file() or self.jobs.busy
                or (self._observer and not self._observer.done())):
            return
        if _dict(await self.runtime.status())["state"] != "disconnected":
            return
        if self._observer and not self._observer.done():
            return
        self.jobs.recovery = "正在核对上次任务及原实例，未申请新卡。"
        self._observer = asyncio.create_task(recover(self, path))
        await self.jobs._notify()

    async def stop_observation(self):
        if self._observer and not self._observer.done():
            self._observer.cancel()
            await asyncio.gather(self._observer, return_exceptions=True)
            self.jobs.recovery = "只读跟踪已停止，请核对原实例计费。"
            await self.jobs._notify()

    async def drain(self):
        if self._background is not None:
            await asyncio.shield(self._background)
        await self.jobs.drain()

    async def shutdown(self):
        self._closed = True
        await self.stop_observation()
        if self._background is not None and not self._background.done():
            self._background.cancel()
            await asyncio.gather(self._background, return_exceptions=True)
        await self.jobs.close()
        await self.engine.aclose()


def make_service(runtime, config, recipes, hub, auth=None, **kwargs):
    return BetterColabService(runtime, config, recipes, hub, auth, **kwargs)
