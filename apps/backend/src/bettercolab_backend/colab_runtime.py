"""Colab lifecycle and 2-second telemetry, with an idle-release watchdog."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
import math
from pathlib import Path
import time
from typing import Any

from .auth import AuthManager, ProviderError
from .provider import AllocationEmpty, ColabProvider, ReleasedAfterFailure
from .drive_auth import DriveConfirmation


_FIELDS = (
    "vramTotalGb", "vramUsedGb", "ramTotalGb", "ramUsedGb", "driveTotalGb", "driveUsedGb",
    "cuRemaining", "cuBurnRatePerHour",
)
_AUTH_GPU = {"T4", "L4", "A100_40G", "A100_80G", "H100", "G4", "AUTO"}


class RuntimeManager:
    def __init__(self, provider: Any, config: Any, hub: Any, clock: Callable[[], float] = time.monotonic):
        self.provider = provider
        self.config = config
        self.hub = hub
        self.clock = clock
        self._state = "disconnected"
        self._gpu = "AUTO"
        self._extra: dict[str, Any] = {}
        self._metrics = {name: 0.0 for name in _FIELDS}
        self._last_active = self.clock()
        self._active = 0
        self._generation = 0
        self._lock = asyncio.Lock()
        self._ticker: asyncio.Task | None = None
        self._poll: asyncio.Task | None = None
        self._attempt: asyncio.Task | None = None
        self._confirmation: DriveConfirmation | None = None
        self._release_task: asyncio.Task | None = None
        self._account_task: asyncio.Task | None = None
        self._account_epoch = 0
        self._cu_revision = 0
        self._account_bound: bool | None = None
        self._account_next = 0.0
        self._closing = False
        # Inherited by provider-created tasks (including telemetry's gather).
        # A late completion must never publish a previous account/session's CU.
        self._observer_epoch = ContextVar("provider_epoch", default=None)
        observers = getattr(provider, "set_observers", None)
        if observers:
            observers(progress=self._progress, account=self._observe_account)
        self._callbacks: list[Callable[[], Awaitable[None]]] = []
        self._warned_sample = False

    @property
    def cli_ready(self) -> bool:
        return bool(getattr(self.provider, "ready", True))

    def add_disconnect_callback(self, callback: Callable[[], Awaitable[None]]) -> None:
        self._callbacks.append(callback)

    def touch(self) -> None:
        self._last_active = self.clock()

    def begin_activity(self) -> None:
        self._active += 1
        self.touch()

    def end_activity(self) -> None:
        self._active = max(0, self._active - 1)
        self.touch()

    def _idle(self) -> int:
        cfg = self.config.get()
        if isinstance(cfg, dict):
            minutes = cfg.get("idleTimeoutMinutes", 30)
        else:
            minutes = getattr(cfg, "idleTimeoutMinutes", 30)
        full = max(1, int(minutes)) * 60
        if self._state == "disconnected":
            return 0
        if self._active or self._state == "connecting":
            return full
        return max(0, math.ceil(full - (self.clock() - self._last_active)))

    def set_active(self, model_id: str | None, variant_id: str | None, tunnel_port: int | None = None) -> None:
        for name, value in (("activeModelId", model_id), ("activeVariantId", variant_id)):
            if value is None:
                self._extra.pop(name, None)
            else:
                self._extra[name] = value
        if model_id is not None:
            self._extra["activeSource"] = getattr(self, "loaded_source", "drive")
        else:
            self._extra.pop("activeSource", None)
        if tunnel_port is not None:
            self._extra["tunnelPort"] = tunnel_port
        elif model_id is None:
            self._extra.pop("tunnelPort", None)

    def _accept_sample(self, values: dict[str, Any]) -> None:
        for key in _FIELDS:
            number = values.get(key)
            if type(number) in (float, int) and math.isfinite(number) and number >= 0:
                self._metrics[key] = number
        if "vramUsedGb" in values:
            self._extra.pop("gpuUtilization", None)
            pct = values.get("gpuUtilization")
            if type(pct) is int and 0 <= pct <= 100:
                self._extra["gpuUtilization"] = pct
        name = values.get("gpuName")
        if isinstance(name, str) and name.strip():
            self._extra["gpuName"] = name[:200]
        port = values.get("tunnelPort")
        if type(port) is int and 1024 <= port <= 65535:
            self._extra["tunnelPort"] = port

    def _snapshot(self) -> dict[str, Any]:
        snapshot = {"state": self._state, "gpuTier": self._gpu, **self._metrics, **self._extra,
                    "idleRemainingSeconds": self._idle()}
        if self._confirmation and self._confirmation.pending_id and not self._release_task:
            snapshot["drivePromptId"] = self._confirmation.pending_id
        return snapshot

    def confirm_drive(self, prompt_id: str) -> bool:
        return (self._state == "connecting" and self._release_task is None
                and self._confirmation is not None and self._confirmation.confirm(prompt_id))

    async def drive_browser(self, prompt_id: str, reopen: bool):
        current = self._confirmation
        if current and self._state == "connecting" and self._release_task is None:
            result = await current.browser(prompt_id, reopen)
            if self._confirmation is current and self._release_task is None:
                return result

    def drive_destination(self, ticket: str):
        if self._confirmation and self._state == "connecting" and self._release_task is None:
            return self._confirmation.destination(ticket)

    def _epoch(self) -> tuple[int, int]:
        return self._generation, self._account_epoch

    async def _progress(self, message: str) -> None:
        if self._state == "connecting" and self._observer_epoch.get() == self._epoch():
            await self.hub.log("INFO", "colab", message)

    async def _observe_account(self, credits: tuple[float, float]) -> None:
        if self._observer_epoch.get() != self._epoch() or self._account_bound is False:
            return
        balance = credits[0]
        if type(balance) not in (float, int) or not math.isfinite(balance) or balance < 0:
            return
        self._metrics["cuRemaining"] = balance
        self._cu_revision += 1
        await self._publish()

    def _schedule_account(self) -> None:
        # The HTTP status path only reads local data. At most one bounded CU
        # lookup runs in the background while idle/error, never while allocating.
        if (self._closing or self._account_bound is False
                or self._state not in ("disconnected", "error") or self._release_task is not None
                or not callable(getattr(self.provider, "account_cu", None))
                or (self._account_task is not None and not self._account_task.done())
                or self.clock() < self._account_next):
            return
        self._account_next = self.clock() + 20
        self._account_task = asyncio.create_task(self._refresh_account(self._epoch()))

    async def _refresh_account(self, epoch: tuple[int, int]) -> None:
        token = self._observer_epoch.set(epoch)
        revision = self._cu_revision
        try:
            # This task never delays status(). Leave room for the separate
            # ADC refresh/permission check and the CU HTTP request itself.
            async with asyncio.timeout(100):
                cu = await self.provider.account_cu()
            # Unchanged and even genuine zero balances are new observations.
            # The real provider already notified us on a network read.
            if cu is not None and self._cu_revision == revision:
                await self._observe_account(cu)
        except Exception:
            # Never convert a transient refresh failure into a zero balance.
            if epoch == self._epoch():
                self._account_next = self.clock() + 5
        finally:
            self._observer_epoch.reset(token)

    async def reset_account_cache(self, *, refresh: bool = False) -> None:
        self._account_epoch += 1
        epoch = self._account_epoch
        self._account_bound = refresh
        self._account_next = 0.0
        previous, self._account_task = self._account_task, None
        if previous and not previous.done():
            previous.cancel()
            await asyncio.gather(previous, return_exceptions=True)
        if self._account_epoch != epoch:
            return
        clear = getattr(self.provider, "clear_account_cache", None)
        if callable(clear):
            clear()
        self._metrics["cuRemaining"] = self._metrics["cuBurnRatePerHour"] = 0.0
        await self._publish()
        self._schedule_account()

    async def status(self) -> dict[str, Any]:
        self._schedule_account()
        return self._snapshot()

    async def connect(self, gpu_tier: str, high_mem: bool = True, *, manual_drive: bool = False) -> dict[str, Any]:
        if gpu_tier not in _AUTH_GPU:
            raise ProviderError("不支持的 Colab GPU 型号。")
        async with self._lock:
            if self._closing or self._release_task is not None:
                raise ProviderError("正在释放上一次 Colab 会话，请稍后再连接。", status_code=409)
            if self._state in ("connected", "connecting") and self._gpu != gpu_tier:
                raise ProviderError("请先断开当前 Colab 实例再更换 GPU。", status_code=409)
            if self._state == "connected":
                return self._snapshot()
            if self._state == "error":
                raise ProviderError("请先断开上一次 Colab 会话，再连接。", status_code=409)
            if self._state != "connecting":
                self._state = "connecting"
                self._gpu = gpu_tier
                self._generation += 1
                self.touch()
                if self._account_task and not self._account_task.done():
                    self._account_task.cancel()
                self._confirmation = DriveConfirmation() if manual_drive else None
                self._attempt = asyncio.create_task(self._connect_attempt(gpu_tier, high_mem, self._epoch()))
                await self._publish()
            attempt = self._attempt
            assert attempt is not None
        # In particular, do NOT hold _lock while Google allocates or mounts.
        try:
            return await asyncio.shield(attempt)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                # A cancelled HTTP handler must not abandon a running allocation.
                if self._attempt is attempt:
                    await self.disconnect()
                raise
            # Explicit /disconnect cancelled the child, not this HTTP handler:
            # wait for the SAME cleanup, including refusal if release is unknown.
            release = self._release_task
            if release is not None:
                return await asyncio.shield(release)
            if self._state == "error":
                raise ProviderError("Google 未确认释放实例，请重试断开。") from None
            return self._snapshot()

    async def _connect_attempt(self, gpu: str, high_mem: bool, epoch: tuple[int, int]) -> dict[str, Any]:
        token = self._observer_epoch.set(epoch)
        try:
            options = {"confirmation": self._confirmation} if self._confirmation else {}
            result = await self.provider.connect(gpu, high_mem, **options)
            if self._release_task is not None or self._generation != epoch[0]:
                # Even a provider that ignored cancellation may have acquired
                # an instance. The disconnect worker owns the final sweep.
                raise asyncio.CancelledError()
            if isinstance(result, dict):
                self._accept_sample(result)
            self._state = "connected"
            self.touch()
            await self._publish()
            await self.hub.log("INFO", "colab", "Colab 实例、Google Drive 和 SSH 回环通道已验证。")
            return self._snapshot()
        except (AllocationEmpty, ReleasedAfterFailure):
            if self._release_task is None and self._generation == epoch[0]:
                self._state = "disconnected"
                self._metrics["cuBurnRatePerHour"] = 0.0
                await self._publish()
            raise
        except (Exception, asyncio.CancelledError):
            if self._release_task is None and self._generation == epoch[0]:
                self._state = "error"
                await self._publish()
                await self.hub.log("ERROR", "colab", "Colab 连接未完成；未启用任何降级连接。")
            raise
        finally:
            self._confirmation = None
            self._observer_epoch.reset(token)

    async def disconnect(self, *, idle_only: bool = False) -> dict[str, Any]:
        async with self._lock:
            if self._release_task is None:
                if self._state == "disconnected" or (idle_only and (
                    self._state != "connected" or self._active or self._idle() > 0
                )):
                    return self._snapshot()
                self._generation += 1
                self._release_task = asyncio.create_task(self._release(idle_only))
            release = self._release_task
        # Coalesce concurrent requests; a disconnected HTTP client cannot
        # cancel the billable resource cleanup midway through its release.
        return await asyncio.shield(release)

    async def _release(self, idle_only: bool) -> dict[str, Any]:
        try:
            pending = [task for task in (self._poll, self._attempt, self._account_task)
                       if task is not None and not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self._poll = self._attempt = self._account_task = None
            was_connected = self._state == "connected"
            try:
                # Idempotent: also reconciles unknown results for our own nbh.
                await self.provider.disconnect()
            except (Exception, asyncio.CancelledError):
                self._state = "error"
                await self._publish()
                await self.hub.log("ERROR", "colab", "Google 未确认释放实例，请重试断开并核对剩余额度。")
                raise
            self._state = "disconnected"
            self._extra.clear()
            balance = self._metrics["cuRemaining"]
            self._metrics = {name: 0.0 for name in _FIELDS}
            self._metrics["cuRemaining"] = balance
            await self._publish()
            # Do not admit a new connection until the old session's local jobs
            # have closed, or those callbacks could tear down the new model.
            for callback in tuple(self._callbacks):
                try:
                    await callback()
                except Exception:
                    await self.hub.log("WARN", "colab", "实例已释放，但本地推理状态清理失败。")
            await self.hub.log("WARN" if idle_only else "INFO", "colab", (
                "Colab 实例超过闲置时限，已自动释放。"
                if idle_only else "Colab 实例已断开并释放。" if was_connected
                else "已完成本次连接清理。下次申请前会重新核对账号的实例和费率。"
            ))
            return self._snapshot()
        finally:
            self._release_task = None

    async def _publish(self) -> None:
        await self.hub.publish("telemetry.tick", {"state": self._state, "gpuTier": self._gpu,
                               **self._metrics, "idleRemainingSeconds": self._idle(),
                               **({"activeSource": self._extra["activeSource"]} if "activeSource" in self._extra else {}),
                               **({"gpuUtilization": self._extra["gpuUtilization"]} if "gpuUtilization" in self._extra else {})})

    async def _fetch_sample(self) -> None:
        epoch = self._epoch()
        token = self._observer_epoch.set(epoch)
        try:
            values = await self.provider.telemetry()
            if isinstance(values, dict) and self._epoch() == epoch and self._state == "connected":
                self._accept_sample(values)
                if self._warned_sample:
                    await self.hub.log("INFO", "telemetry", "已恢复 Colab 遥测。")
                    self._warned_sample = False
        except Exception:
            if self._epoch() == epoch and self._state == "connected" and not self._warned_sample:
                self._extra.pop("gpuUtilization", None)
                self._warned_sample = True
                await self.hub.log("WARN", "telemetry", "暂时无法刷新 Colab 遥测；保留上次确认数据。")
        finally:
            self._observer_epoch.reset(token)

    async def sample_once(self) -> None:
        """Sample/emit once, or release when idle. Exposed for deterministic tests."""
        if self._state != "connected":
            return
        if not self._active and self._idle() == 0:
            await self.disconnect(idle_only=True)
            return
        await self._fetch_sample()
        await self._publish()

    async def _watch_panel(self):
        probe = getattr(self, "panel_busy", None)
        if probe is None:
            return
        try:
            if await probe() and self.panel_busy is probe:
                self.touch()
        except Exception:
            # Do not silently turn a failed browser check into unlimited idle billing.
            if self._idle() <= 10:
                await self.hub.log("WARN","colab","面板状态暂不可读，请核对原任务与闲置计费。")

    async def _loop(self) -> None:
        next_tick = time.monotonic()
        while True:
            next_tick += 2
            await asyncio.sleep(max(0.0, next_tick - time.monotonic()))
            if self._state != "connected" or self._release_task is not None:
                self._schedule_account()
                continue
            if not self._active and getattr(self,"panel_busy",None):
                await self._watch_panel()
            if not self._active and self._idle() == 0:
                try:
                    await self.disconnect(idle_only=True)
                except Exception:
                    # Keep error visible. No automatic creation of another runtime.
                    pass
                continue
            if self._poll is None or self._poll.done():
                self._poll = asyncio.create_task(self._fetch_sample())
            await self._publish()

    async def start(self) -> None:
        self._closing = False
        if self._ticker is None:
            self._ticker = asyncio.create_task(self._loop())

    async def stop(self, *, release: bool = True) -> None:
        self._closing = True
        if self._account_task is not None and not self._account_task.done():
            self._account_task.cancel()
            await asyncio.gather(self._account_task, return_exceptions=True)
        if self._ticker is not None:
            self._ticker.cancel()
            with suppress(asyncio.CancelledError):
                await self._ticker
            self._ticker = None
        if self._poll is not None:
            self._poll.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll
            self._poll = None
        try:
            # Desktop shutdown detaches local resources. Only finish a release
            # already requested by the user or idle policy, never initiate one.
            if self._release_task is not None:
                await asyncio.shield(self._release_task)
            elif release and self._state != "disconnected":
                await self.disconnect()
        finally:
            close = getattr(self.provider, "close", None)
            if close is not None:
                await close()

    async def run(
        self, script: str, *, timeout: float = 60.0,
        on_line: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        return await self.provider.run(script, timeout=timeout, on_line=on_line)

    async def forward(self, remote_port: int) -> int:
        port = await self.provider.forward(remote_port)
        self._extra["tunnelPort"] = port
        return port

    async def fetch(self, remote_path: str, local_path: Path, *, timeout: float = 300.0) -> None:
        await self.provider.fetch(remote_path, local_path, timeout=timeout)


def make_runtime(state_dir: Path, config: Any, hub: Any) -> tuple[AuthManager, RuntimeManager]:
    proxy_setting = lambda: config.get().networkProxyUrl
    auth = AuthManager(state_dir, proxy_setting=proxy_setting)
    provider = ColabProvider(auth, state_dir, proxy_setting=proxy_setting)
    return auth, RuntimeManager(provider, config, hub)
