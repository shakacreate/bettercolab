"""Loopback-only HTTP/WS entry point and exact BetterColab REST surface."""

from __future__ import annotations

import argparse
import asyncio
import errno
import os
import socket
import sys
import threading
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from inspect import isawaitable
from pathlib import Path
from typing import Any

import anyio
import uvicorn
import yaml
from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.responses import RedirectResponse
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.websockets import WebSocketDisconnect

from bettercolab_backend.local_llm import LocalLLM, Completion, Selection
from bettercolab_backend.config import ConfigStore, resolve_shared
from bettercolab_backend.panels import PanelRequest, operate
from bettercolab_backend.profiles import Profiles, AccountRequest
from bettercolab_backend.cloud import Cloud, Discovery, Run, CLOUD_MODELS
from bettercolab_backend.models import (
    AppConfig, AppConfigPatch, AuthStatus, AuthLogin, ColabConnect, ColabStatus, EasyDeploy, EasySwitch, DriveConfirm, DriveBrowser,
    WorkflowInput, WorkflowReceipt, GalleryChange, QueueChange, QueueSettings, Gallery, GenerationJob, Health, JobInput, JobList, LogEntries, ModelList, PipelineState,
    VariantSelection, DownloadSelection, VerifyReport, UninstallSelection, UninstallResult, MaintenanceSelection, MaintenanceResult,
)
from bettercolab_backend.recipe_manager import RecipeManager, RecipeNotFound
from bettercolab_backend.ws_hub import EventHub

VERSION = "1.4.1"
HOST = "127.0.0.1"
DEFAULT_PORT = 8765
_ORIGINS = (
    "tauri://localhost", "http://tauri.localhost", "https://tauri.localhost",
    "http://localhost:5173", "http://127.0.0.1:5173",
)


class LocalOriginGuard:
    """Refuse cross-origin simple POSTs and cross-origin WebSocket handshakes.

    CORS alone does not prevent browsers from issuing a simple POST while hiding
    its response. Local non-browser clients have no Origin header.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] in {"http", "websocket"}:
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            host = headers.get("host")
            if origin is not None and origin not in _ORIGINS and not (
                origin == f"http://{host}" and (host or "").split(":")[0] in {"127.0.0.1", "localhost"}
            ):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await Response(status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def _optional_call(value: Any, method: str, *args: Any) -> Any:
    fn = getattr(value, method, None)
    if fn is not None:
        result = fn(*args)
        return await result if isawaitable(result) else result
    return None


def create_app(
    *,
    state_dir: Path | str | None = None,
    contracts_root: Path | str | None = None,
    config: ConfigStore | None = None,
    recipes: RecipeManager | None = None,
    hub: EventHub | None = None,
    auth: Any = None,
    runtime: Any = None,
    service: Any = None,
    deployer: Any = None,
    engine: Any = None,
    jobs: Any = None,
    catalog_path: Path | str | None = None,
    desktop_sidecar: bool = False,
) -> FastAPI:
    from bettercolab_backend.auth import ProviderError
    from bettercolab_backend.deployer import GateError
    from bettercolab_backend.service import MaintenanceConflict

    state = Path(state_dir).expanduser() if state_dir is not None else Path.home() / ".bettercolab"
    shared = resolve_shared(contracts_root)
    config = config if config is not None else ConfigStore(state)
    if recipes is not None and catalog_path is not None:
        raise ValueError("provide an injected RecipeManager or one explicit catalog, not both")
    if recipes is None:
        selected_catalog = catalog_path if catalog_path is not None else os.environ.get("BETTERCOLAB_CATALOG_PATH") or None
        recipes = RecipeManager(shared, state / "recipes", catalog_path=selected_catalog)
    if hasattr(recipes, "restore_imports"):
        recipes.restore_imports(getattr(config, "state_dir", state))
    if hub is None:
        hub = EventHub(shared)
        hub.restore_failures(state)
    if runtime is None or auth is None:
        from bettercolab_backend.colab_runtime import make_runtime

        default_auth, default_runtime = make_runtime(state, config, hub)
        auth = auth if auth is not None else default_auth
        runtime = runtime if runtime is not None else default_runtime
    if service is None:
        from bettercolab_backend.service import BetterColabService

        service = BetterColabService(
            runtime, config, recipes, hub, auth=auth, deployer=deployer, engine=engine, jobs=jobs,
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        for name, reason in recipes.rejected:
            await hub.log("WARN", "recipes", f"已隔离 {name}: {reason}")
        try:
            await _optional_call(runtime, "start")
            await _optional_call(service, "start_up")
            yield
        finally:
            try:
                await _optional_call(service, "shutdown")
            finally:
                if desktop_sidecar:
                    await runtime.stop(release=False)
                else:
                    await _optional_call(runtime, "stop")

    app = FastAPI(
        title="BetterColab Local Backend API", version=VERSION,
        openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False, lifespan=lifespan,
    )
    app.add_middleware(LocalOriginGuard)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"], www_redirect=False)
    app.add_middleware(
        CORSMiddleware, allow_origins=list(_ORIGINS),
        allow_methods=["GET", "POST", "PATCH"], allow_headers=["Content-Type"],
    )
    for name, value in {
        "config": config, "recipes": recipes, "hub": hub, "auth": auth, "runtime": runtime,
        "service": service, "deployer": getattr(service, "deployer", deployer), "jobs": getattr(service, "jobs", jobs),
    }.items():
        setattr(app.state, name, value)

    openapi_doc = yaml.safe_load((shared / "schemas" / "openapi.yaml").read_text(encoding="utf-8"))
    app.openapi = lambda: deepcopy(openapi_doc)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(_request, exc: StarletteHTTPException) -> Response:
        return Response(status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(GateError)
    async def handle_gate_error(_request, exc: GateError) -> JSONResponse:
        report = VerifyReport.model_validate(exc.report)
        return JSONResponse(status_code=409, content=report.model_dump(mode="json", exclude_none=True))

    @app.exception_handler(MaintenanceConflict)
    async def handle_conflict(_request, exc: MaintenanceConflict) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ProviderError)
    async def handle_provider_error(_request, exc: ProviderError) -> JSONResponse:
        from bettercolab_backend.ws_hub import sanitize_log
        message = sanitize_log(str(exc))
        await hub.log("ERROR", "google", message)
        return JSONResponse(status_code=503, content={"detail":message})

    @app.exception_handler(RecipeNotFound)
    async def handle_recipe_not_found(_request, exc: RecipeNotFound) -> Response:
        await hub.log("WARN", "recipes", str(exc))
        return Response(status_code=404)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request, exc: RequestValidationError) -> Response:
        # Log fields and reason, never raw submitted data.
        reasons = ", ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['type']}" for item in exc.errors()
        )
        await hub.log("WARN", "api", f"Invalid request: {reasons}")
        return Response(status_code=422)

    @app.exception_handler(ValueError)
    async def handle_value_error(_request, exc: ValueError) -> JSONResponse:
        from bettercolab_backend.ws_hub import sanitize_log
        message = sanitize_log(str(exc))
        await hub.log("WARN", "api", message)
        return JSONResponse(status_code=400, content={"detail": message})

    @app.exception_handler(RuntimeError)
    async def handle_runtime_error(_request, exc: RuntimeError) -> JSONResponse:
        from bettercolab_backend.ws_hub import sanitize_log
        message = sanitize_log(str(exc))
        await hub.log("ERROR", "backend", message)
        return JSONResponse(status_code=503, content={"detail": message})

    cloud = Cloud(service)
    profiles = Profiles()
    switching_account = False

    def guard_login():
        if switching_account:
            raise MaintenanceConflict("正在切换 Google 账号，请稍后再试。")

    @app.post("/api/v1/accounts")
    async def accounts(payload: AccountRequest):
        nonlocal switching_account
        async with profiles.lock:
            if payload.provider != "google" or payload.action not in ("select", "addGoogle"):
                return await profiles.process(payload, auth, cloud)
            switching_account = True
            try:
                async with service._operation_lock:
                    service._guard()
                    status = await runtime.status()
                    receipt = service._receipt()
                    if ((receipt and receipt.is_file()) or (status.state if isinstance(status, ColabStatus) else status["state"]) != "disconnected"
                            or getattr(service.jobs, "recovery", "") or getattr(auth, "login_pending", False)):
                        raise MaintenanceConflict("请先核对任务并断开实例，再切换 Google 账号。")
                    result = await profiles.process(payload, auth, cloud)
                    service._checks.clear()
                    await reset_account_metrics(refresh=True)
                    return result
            finally:
                switching_account = False

    @app.post("/api/v1/cloud/unload")
    async def cloud_unload():
        await service.cloud_unload()
        return {"unloaded": True}

    @app.get("/api/v1/cloud/models")
    async def cloud_models():
        return {"models": [dict(id=k, **v) for k, v in CLOUD_MODELS.items()]}

    @app.post("/api/v1/cloud/instances")
    async def cloud_instances(payload: Discovery):
        return await cloud.discover(payload)

    @app.post("/api/v1/cloud/run")
    async def cloud_run(payload: Run):
        return await cloud.run(payload)

    writer = LocalLLM(state / "llm")

    @app.get("/api/v1/local-llm")
    async def local_models():
        return writer.catalog()

    @app.post("/api/v1/local-llm/download")
    async def local_install(payload: Selection):
        return await writer.install(payload.modelId, config.get().networkProxyUrl)

    @app.post("/api/v1/local-llm/generate")
    async def local_generate(payload: Completion):
        return await writer.generate(payload.modelId, payload.prompt)

    @app.get("/api/v1/health", response_model=Health, response_model_exclude_none=True)
    async def health():
        flag = getattr(runtime, "cli_ready", False)
        flag = flag() if callable(flag) else flag
        return Health(status="ok", version=VERSION, cliReady=bool(await flag if isawaitable(flag) else flag))

    @app.get("/api/v1/auth/status", response_model=AuthStatus, response_model_exclude_none=True)
    async def auth_status():
        return await auth.status()

    async def reset_account_metrics(*, refresh: bool) -> None:
        # Runtime metrics and the provider TTL cache belong to the same Google
        # account. Invalidate both before returning to the connected UI.
        if callable(getattr(runtime, "reset_account_cache", None)):
            await runtime.reset_account_cache(refresh=refresh)
        else:
            await _optional_call(getattr(runtime, "provider", None), "clear_account_cache")

    @app.post("/api/v1/auth/login", response_model=AuthStatus, response_model_exclude_none=True)
    async def auth_login(payload: AuthLogin | None = None):
        guard_login()
        if payload is not None and payload.method != "auto":
            s = await runtime.status()
            if (s.state if isinstance(s, ColabStatus) else s["state"]) != "disconnected":
                raise MaintenanceConflict("请先断开当前 Colab 实例，再切换授权方式。")
        result = await auth.login(payload.method) if payload is not None else await auth.login()
        await reset_account_metrics(refresh=result.authenticated if isinstance(result, AuthStatus)
                                    else result["authenticated"])
        await _optional_call(service, "resume_observation")
        return result

    @app.post("/api/v1/auth/cancel", response_model=AuthStatus, response_model_exclude_none=True)
    async def auth_cancel():
        return await auth.cancel()

    @app.post("/api/v1/auth/logout", response_class=Response)
    async def auth_logout():
        guard_login()
        await _optional_call(service, "stop_observation")
        current = await runtime.status()
        if (current.state if isinstance(current, ColabStatus) else current["state"]) != "disconnected":
            await runtime.disconnect()
        try:
            await auth.logout()
        finally:
            # Even a locked OS keyring must not leave the old balance on screen.
            await reset_account_metrics(refresh=False)
        return Response(status_code=200)

    @app.get("/api/v1/config", response_model=AppConfig, response_model_exclude_none=True)
    def get_config():
        return config.get()

    @app.patch("/api/v1/config", response_model=AppConfig, response_model_exclude_none=True)
    async def patch_config(payload: AppConfigPatch):
        updater = getattr(service, "patch_config", None)
        if callable(updater):
            return await updater(payload)
        return await asyncio.to_thread(config.patch, payload)

    @app.post("/api/v1/config/maintenance", response_model=MaintenanceResult, response_model_exclude_none=True)
    async def maintenance(payload: MaintenanceSelection):
        try:
            return await service.maintenance(payload.action)
        except ValueError as exc:
            raise MaintenanceConflict(str(exc)) from None

    @app.get("/api/v1/colab/status", response_model=ColabStatus, response_model_exclude_none=True)
    async def colab_status():
        return await runtime.status()

    @app.post("/api/v1/colab/connect", response_model=ColabStatus, response_model_exclude_none=True)
    async def colab_connect(payload: ColabConnect):
        guard_login()
        if payload.manualDrive:
            return await runtime.connect(payload.gpuTier, payload.highMem, manual_drive=True)
        return await runtime.connect(payload.gpuTier, payload.highMem)

    no_cache = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

    @app.post("/api/v1/colab/drive-browser")
    async def drive_browser(payload: DriveBrowser):
        entry = await _optional_call(runtime, "drive_browser", payload.promptId, payload.reopen)
        if entry is None:
            return Response(status_code=409, headers=no_cache)
        return JSONResponse(entry, headers=no_cache)

    @app.get("/api/v1/colab/drive-browser/{ticket}", response_class=Response)
    async def drive_destination(ticket: str, request: Request):
        # Pasted top-level browser navigations only. Never disclose Google
        # credentials to the renderer, WS, logs, fetch clients or external sites.
        if (request.headers.get("sec-fetch-mode") != "navigate"
                or request.headers.get("sec-fetch-dest") != "document"
                or request.headers.get("sec-fetch-site") != "none"
                or request.headers.get("origin")):
            return Response(status_code=403, headers=no_cache)
        target = await _optional_call(runtime, "drive_destination", ticket)
        if not target:
            return Response("授权入口已过期，请回到 BetterColab 查看连接状态。",
                            status_code=410, media_type="text/plain", headers=no_cache)
        return RedirectResponse(target, status_code=303, headers=no_cache)

    @app.post("/api/v1/colab/drive-confirm", status_code=204, response_class=Response)
    async def drive_confirm(payload: DriveConfirm):
        accepted = await _optional_call(runtime, "confirm_drive", payload.promptId)
        return Response(status_code=204 if accepted else 409)

    @app.post("/api/v1/colab/disconnect", response_model=ColabStatus, response_model_exclude_none=True)
    async def colab_disconnect():
        return await runtime.disconnect()

    @app.post("/api/v1/workflows", response_model=WorkflowReceipt)
    async def import_workflow(payload: WorkflowInput):
        from .workflow_import import save_import
        async with service._operation_lock:
            service._guard()
            manifest, variant = recipes.variant(payload.modelId, payload.variantId)
            task, graph = save_import(config.state_dir, manifest, variant, payload.graph)
            recipes.add_task(payload.modelId, task)
            if service.engine.current == (payload.modelId, payload.variantId):
                adapter = service.engine.active()
                adapter.manifest = recipes.get(payload.modelId)
                adapter.graphs[task["id"]] = graph
            return {"taskId": task["id"]}

    @app.get("/api/v1/models", response_model=ModelList, response_model_exclude_none=True)
    async def model_list():
        return {"models": [
            {"manifest": manifest, "verifyByVariant": service.cached_verifications(manifest["id"])}
            for manifest in recipes.list_manifests()
        ]}

    @app.post("/api/v1/models/{modelId}/verify", response_model=VerifyReport, response_model_exclude_none=True)
    async def model_verify(modelId: str, payload: VariantSelection):
        return await service.verify(modelId, payload.variantId)

    @app.post("/api/v1/models/{modelId}/download", status_code=202, response_class=Response)
    async def model_download(modelId: str, payload: DownloadSelection):
        await service.download(modelId, payload.variantId, resume=False, backup_local=payload.backupLocal)
        return Response(status_code=202)

    @app.post("/api/v1/models/{modelId}/resume-missing", status_code=202, response_class=Response)
    async def model_resume(modelId: str, payload: DownloadSelection):
        await service.download(modelId, payload.variantId, resume=True, backup_local=payload.backupLocal)
        return Response(status_code=202)

    @app.post("/api/v1/models/{modelId}/uninstall", response_model=UninstallResult, response_model_exclude_none=True)
    async def model_uninstall(modelId: str, payload: UninstallSelection):
        try:
            return await service.uninstall(modelId, payload)
        except ValueError as exc:
            raise MaintenanceConflict(str(exc)) from None

    @app.post("/api/v1/models/{modelId}/switch", response_class=Response, responses={409: {"model": VerifyReport}})
    async def model_switch(modelId: str, payload: EasySwitch):
        result = await service.switch(modelId, payload.variantId, **({"source": "hf"} if payload.source == "hf" else {}))
        return _action_response(result, 200)

    @app.post("/api/v1/deploy/start", status_code=202, response_class=Response, responses={409: {"model": VerifyReport}})
    async def deploy_start(payload: EasyDeploy):
        result = await service.start(payload.modelId, payload.variantId, **({"source": "hf"} if payload.source == "hf" else {}))
        return _action_response(result, 202)

    @app.get("/api/v1/deploy/status", response_model=PipelineState, response_model_exclude_none=True)
    async def deploy_status():
        return service.status()

    @app.get("/api/v1/jobs", response_model=JobList, response_model_exclude_none=True)
    async def job_list():
        return {"jobs": service.list_jobs(), "queue": service.jobs.snapshot()}

    @app.patch("/api/v1/queue", response_model=QueueSettings)
    async def queue_update(payload: QueueChange):
        return await service.jobs.change(**payload.model_dump(exclude_none=True))

    @app.post("/api/v1/chains/{batchId}/stitch", response_model=Gallery, response_model_exclude_none=True)
    async def stitch_chain(batchId: str):
        from .chain import stitch
        async with service._operation_lock:
            service._guard()
            await stitch(service._gallery, service._settings()["localOutputDir"], batchId)
            return {"items": service.gallery()}

    @app.patch("/api/v1/gallery", response_model=Gallery, response_model_exclude_none=True)
    async def gallery_update(payload: GalleryChange):
        async with service._operation_lock:
            if payload.action == "archive":
                service._guard()
            items = service._gallery.change(service._settings()["localOutputDir"], payload.ids, payload.action)
            return {"items": items}

    @app.post("/api/v1/jobs", status_code=202, response_model=GenerationJob, response_model_exclude_none=True)
    async def job_submit(payload: JobInput):
        return await service.submit(
            **payload.model_dump(exclude_none=True),
        )

    @app.post("/api/v1/jobs/{jobId}/cancel", response_class=Response)
    async def job_cancel(jobId: str):
        try:
            await service.cancel(jobId)
        except KeyError:
            await hub.log("WARN", "jobs", "Unknown job")
            return Response(status_code=404)
        return Response(status_code=200)

    @app.get("/api/v1/panel")
    async def panel_status():
        return service.panel.summary() if service.panel else {}

    @app.post("/api/v1/panel")
    async def panel_action(payload: PanelRequest):
        return await operate(service, cloud, payload)

    @app.get("/api/v1/exports")
    async def exports():
        return service.exports()

    @app.post("/api/v1/exports/{jobId}/retry")
    async def redownload(jobId: str):
        return await service.redownload(jobId)

    @app.get("/api/v1/gallery", response_model=Gallery, response_model_exclude_none=True)
    def gallery():
        return {"items": service.gallery()}

    @app.get("/api/v1/logs", response_model=LogEntries, response_model_exclude_none=True)
    async def logs(limit: int = 200):
        return {"entries": hub.logs(limit)}

    @app.websocket("/ws/events")
    async def events(websocket: WebSocket) -> None:
        async with hub.subscribe() as queue:
            await websocket.accept()

            async def receive() -> None:
                while True:
                    raw = await websocket.receive()
                    if raw["type"] == "websocket.disconnect":
                        return
                    # Explicit UI keepalive (same loopback origin guard as REST).
                    if raw.get("text") == "heartbeat":
                        await _optional_call(runtime, "touch")

            async def transmit() -> None:
                while True:
                    item = await queue.get()
                    if item is None:
                        await websocket.close(code=1013)
                        return
                    await websocket.send_json(item)

            # The ASGI server can cancel a connection at the same instant one
            # half receives disconnect. Use a single structured cancellation
            # scope so sibling shutdown never leaks a second CancelledError.
            async with anyio.create_task_group() as group:
                async def run_half(fn):
                    try:
                        await fn()
                    except WebSocketDisconnect:
                        pass
                    finally:
                        group.cancel_scope.cancel()

                group.start_soon(run_half, receive)
                group.start_soon(run_half, transmit)

    return app


def _action_response(result: Any, success_code: int) -> Response:
    if isinstance(result, VerifyReport) and not result.passed:
        return JSONResponse(status_code=409, content=result.model_dump(mode="json", exclude_none=True))
    if isinstance(result, dict) and result.get("passed") is False:
        report = VerifyReport.model_validate(result)
        return JSONResponse(status_code=409, content=report.model_dump(mode="json", exclude_none=True))
    return Response(status_code=success_code)


def _watch_desktop(pipe_fd: int, server: uvicorn.Server) -> None:
    """The desktop owns the only writer. EOF means it is shutting down."""
    try:
        while os.read(pipe_fd, 256):
            pass
    except OSError:
        pass  # Windows can report a broken pipe instead of EOF.
    server.should_exit = True


class _DesktopServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            # Only this child's stdout pipe can authorize desktop startup.
            print(f"BC_READY {self.config.port}", flush=True)


@contextmanager
def _desktop_instance(port: int):
    """Keep two Windows desktops from opening the same queue on different ports."""
    if os.name != "nt":
        yield
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, rf"Local\dev.bettercolab.desktop.{port}")
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        if error == 183:  # ERROR_ALREADY_EXISTS
            print("BC_DUPLICATE", flush=True)
            raise SystemExit(1)
        yield
    finally:
        kernel.CloseHandle(handle)


def _bind_desktop(listener: socket.socket, port: int, auto_port: bool) -> int:
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        listener.bind((HOST, port))
    except OSError as exc:
        if not auto_port or (exc.errno not in (errno.EADDRINUSE, errno.EACCES)
                             and getattr(exc, "winerror", None) not in (10013, 10048)):
            raise
        # Windows can assign 8765 to an outgoing connection without a listener.
        listener.bind((HOST, 0))
    return listener.getsockname()[1]


def _run_desktop(port: int, auto_port: bool) -> None:
    # Reserve the port before opening state or starting account observers.
    # Pass the same socket to Uvicorn so there's no check-then-bind race.
    with _desktop_instance(port), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            port = _bind_desktop(listener, port, auto_port)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
                print("BC_BUSY", flush=True)
            elif exc.errno == errno.EACCES or getattr(exc, "winerror", None) == 10013:
                print("BC_DENIED", flush=True)
            else:
                print("BC_BIND_FAILED", flush=True)
            raise SystemExit(1) from exc
        server = _DesktopServer(uvicorn.Config(
            create_app(desktop_sidecar=True), host=HOST, port=port,
            access_log=False, timeout_graceful_shutdown=1,
        ))
        threading.Thread(target=_watch_desktop, args=(sys.stdin.fileno(), server),
                         name="desktop-lifetime", daemon=True).start()
        server.run(sockets=[listener])


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="BetterColab desktop sidecar (loopback only)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--desktop-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--desktop-auto-port", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--check-storage", action="store_true", help="Probe local export and recovery storage and exit")
    args = parser.parse_args(argv)
    if args.check_storage:
        from .gallery_manager import storage_check
        import json
        result = storage_check(ConfigStore(Path.home() / ".bettercolab"))
        print(json.dumps(result))
        if not result["ok"]:
            raise SystemExit(1)
        return
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.desktop_stdin:
        _run_desktop(args.port, args.desktop_auto_port)
    else:
        uvicorn.run(create_app(), host=HOST, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
