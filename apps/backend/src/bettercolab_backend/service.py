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
        self._gallery = gallery if gallery is not None else GalleryManager()
        self.jobs = jobs if jobs is not None else JobManager(self.engine, self._gallery, hub)
        self._pipeline: dict[str, Any] = {}
        self._reset()
        self._checks: dict[str, dict[str, dict]] = {}
        self._operation_lock = asyncio.Lock()
        self._background: asyncio.Task | None = None
        self._closed = False
        self._observer = None
        if hasattr(runtime, "add_disconnect_callback"):
            runtime.add_disconnect_callback(self._on_disconnect)

    async def _on_disconnect(self):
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
                if message:
                    stage["message"] = message
                if started is not None:
                    stage["durationMs"] = max(0, int((monotonic() - started) * 1000))
                break
        await self._emit_pipeline()

    async def _error(self, key, exc):
        self._pipeline["overallStatus"] = "error"
        await self._stage(key, "error", "操作失败，见运行日志。")
        await self.hub.log("ERROR", "pipeline", f"{key}: {exc}")

    def _guard(self, *, enqueue=False):
        if self._closed:
            raise RuntimeError("服务已停止。")
        if self._background is not None and not self._background.done():
            raise RuntimeError("已有部署或下载操作正在进行。")
        if not enqueue and self.jobs.busy:
            raise RuntimeError("仍有生成任务在运行，请先等待或取消。")

    def _remember(self, report):
        report = _dict(report)
        self._checks.setdefault(report["modelId"], {})[report["variantId"]] = deepcopy(report)
        return report

    def cached_verifications(self, model_id):
        return deepcopy(self._checks.get(model_id, {}))

    async def patch_config(self, changes):
        async with self._operation_lock:
            self._guard()
            if changes.networkProxyUrl is not None and changes.networkProxyUrl != self.config.get().networkProxyUrl:
                if (_dict(await self.runtime.status())["state"] != "disconnected"
                        or getattr(self.auth, "login_pending", False)):
                    raise MaintenanceConflict("请先断开 Colab 或取消正在进行的登录，再更换代理。")
            return self.config.patch(changes)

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
        try:
            report = self._remember(await self.deployer.download(manifest, variant, resume=resume))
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
            state = _dict(await self.runtime.connect(self._settings()["preferredGpuTier"], True))
        if state["state"] != "connected":
            raise RuntimeError("Colab 实例尚未可用；未进入模型部署。")
        await self._stage("instance", "done", started=t)
        if self.auth is not None:
            status = _dict(await self.auth.status())
            if status.get("driveMounted") is False:
                raise RuntimeError("Google Drive 未完成挂载。")
        await self._stage("drive", "done")

    async def start(self, model_id, variant_id):
        """Return a raw failed VerifyReport before accepting a background install."""
        manifest, variant = self.recipes.variant(model_id, variant_id)
        _require_staged_pins(manifest, variant)
        async with self._operation_lock:
            self._guard()
            preflight = getattr(self.engine, "preflight", None)
            if preflight is not None:
                preflight(manifest, variant)
            self._configure_root()
            self._reset(model_id, variant_id)
            await self._stage("auth", "running")
            stage = "auth"
            self.runtime.begin_activity()
            transferred = False
            try:
                await self._ready_to_verify()
                stage = "verify"
                started = monotonic()
                await self._stage(stage, "running")
                report = await self._check(manifest, variant)
                if not report["passed"]:
                    self._pipeline["overallStatus"] = "blocked"
                    await self._stage(stage, "blocked", "权重未通过严格校验。", started)
                    return report
                await self._stage(stage, "done", started=started)
                if preflight is not None:
                    preflight(manifest, variant)
                self._background = asyncio.create_task(self._deploy(manifest, variant), name="bettercolab-deploy")
                transferred = True
                return None
            except Exception as exc:
                current = next((s["id"] for s in self._pipeline["stages"] if s["status"] == "running"), stage)
                await self._error(current, exc)
                raise
            finally:
                if not transferred:
                    self.runtime.end_activity()

    async def _deploy(self, manifest, variant):
        from .deployer import GateError

        stage = "deploy"
        try:
            started = monotonic()
            await self._stage(stage, "running")
            need_install = self.engine.current != (manifest["id"], variant["id"])
            reused = need_install and await self.deployer.install(manifest, variant, skip_pre_scan=True)
            await self._stage(stage, "done", started=started)
            stage = "tunnel"
            started = monotonic()
            await self._stage(stage, "running")
            if need_install and not reused:
                report = await self._check(manifest, variant)
                if not report["passed"]:
                    raise GateError(report)
            await self._load(manifest, variant)
            self._pipeline["overallStatus"] = "ready"
            await self._stage(stage, "done", started=started)
        except GateError as exc:
            self._remember(exc.report)
            self._pipeline["overallStatus"] = "blocked"
            await self._stage(stage, "blocked", "权重状态已变化，未继续部署或加载。")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._error(stage, exc)
        finally:
            self.runtime.end_activity()

    async def _load(self, manifest, variant):
        target = (manifest["id"], variant["id"])
        if self.engine.current == target:
            return
        if self.engine.current is not None:
            await self.engine.unload_current()
            self.runtime.set_active(None, None)
        await self.engine.load_model(manifest, variant)
        self.runtime.set_active(*target, self.engine.port)
        await self.hub.publish("model.switched", {"modelId": target[0], "variantId": target[1]})

    async def switch(self, model_id, variant_id):
        """Verify target even when already loaded. Reject invalid target before unloading."""
        from .deployer import GateError

        manifest, variant = self.recipes.variant(model_id, variant_id)
        _require_staged_pins(manifest, variant)
        async with self._operation_lock:
            self._guard()
            self._configure_root()
            with self._active():
                verdict = await self._check(manifest, variant)
                if not verdict["passed"]:
                    return verdict
                preflight = getattr(self.engine, "preflight", None)
                if preflight is not None:
                    preflight(manifest, variant)
                if self.engine.current != (model_id, variant_id):
                    try:
                        reused = await self.deployer.install(manifest, variant)
                    except GateError as exc:
                        return self._remember(exc.report)
                    if not reused:
                        verdict = await self._check(manifest, variant)
                    if not verdict["passed"]:
                        return verdict
                    await self._load(manifest, variant)
                return None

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
            # Persistent user opt-out always wins over a per-job request.
            config = self.config.get()
            backup = bool(_dict(config)["backupToDrive"] and backupToDrive is not False)
            self.runtime.touch()
            return await self.jobs.submit(manifest, variant, taskId, params, config, backup_to_drive=backup, **options)

    async def cancel(self, jobId):
        await self.jobs.cancel(jobId)

    def gallery(self):
        return self._gallery.list_items(self._settings()["localOutputDir"])

    def _receipt(self):
        state = getattr(self.config, "state_dir", None)
        return state / "active-comfy.json" if state else None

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
