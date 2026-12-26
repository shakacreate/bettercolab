"""Native Windows/Linux Colab provider using first-party protocol from Colab CLI v0.8.1.

Source protocol references:
https://github.com/googlecolab/google-colab-cli/blob/v0.8.1/src/colab_cli/client.py
https://github.com/googlecolab/google-colab-cli/blob/v0.8.1/src/colab_cli/commands/automation.py
https://github.com/googlecolab/google-colab-cli/blob/v0.8.1/src/colab_cli/commands/ssh.py
No public compute tunnel or notebook file. User approves Google OAuth/Drive in their browser.
"""
from __future__ import annotations

from . import runtime_tools

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import shutil
import socket
import tempfile
import time
from typing import Any
from urllib.parse import urlencode, urlsplit
import uuid

import httpx
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosedError, InvalidStatus, WebSocketException

from .auth import AuthManager, ProviderError
from .colab_diagnostics import GoogleError, checked_error, google_json
from .drive_auth import DriveConfirmation, authorize_drive
from .network import ExternalHttp, ws_proxy
from . import ssh_transport


_COLAB = "https://colab.research.google.com"
_PUBLIC = "https://colaboratory.googleapis.com"
_AGENT = "colab-cli"
_MAX_RUN_TIMEOUT = 12 * 3600
_DRIVE = "/content/drive"
_CONTROL_TIMEOUT = 20.0
_AUTH_REFRESH_TIMEOUT = 80.0
_ASSIGN_CANCEL_GRACE = 4.0
_CANCEL_RELEASE_WAIT = 3.0
_KERNEL_RETRY_DELAY = 2.0
_IDLE_GRACE_SECONDS = 5.0
_WORKER_WARMUP_TIMEOUT = 25.0
_UNCERTAIN_CONFIRM_SECONDS = 12.0
# 慢请求先等完原申请核对窗口，避免在上游仍在分配时再次提交。
_SLOW_ASSIGN_SECONDS = 25.0
# Only slow, unexplained allocation 503s qualify for the longer CLI retry budget.
# The grace window runs concurrently with the delay, never instead of it.
_ASSIGN_BACKOFF = (10, 20, 40)
_TRANSIENT_KERNEL_HTTP = {408, 425, 502, 503, 504}


def _timeout_setting(name: str, default: float, ceiling: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (ValueError, OverflowError):
        return default
    return min(value, ceiling) if math.isfinite(value) and value > 0 else default


class AllocationEmpty(ProviderError):
    """原申请、账号实例和计费均已核对为空。"""


class ReleasedAfterFailure(ProviderError):
    """握手失败，且服务端已确认本次实例的释放请求。"""


class _KernelNotReady(ProviderError):
    """Only typed, potentially transient failures of the kernel transport."""

_GPU_TYPES = {"T4", "L4", "A100_40G", "A100_80G", "H100", "G4", "AUTO"}
_GPU_MAP = {"A100_40G": "A100", "A100_80G": "A100"}
# Use only the official Google-operated hosts accepted by this client.
_HOST_SUFFIXES = (".prod.colab.dev", ".colab.googleusercontent.com", ".colab.dev")
_REMOTE_ID = re.compile(r"[a-zA-Z0-9_-]{1,140}")
_KERNEL_ID = re.compile(r"[a-zA-Z0-9_-]{1,100}")


@dataclass(slots=True)
class Runtime:
    endpoint: str
    origin: str
    proxy_token: str = field(repr=False)
    accelerator: str
    gpu_tier: str
    token_expires_at: float = 0


def _origin(value: Any) -> str:
    if not isinstance(value, str):
        raise ProviderError("Colab 实例连接信息无效。")
    u = urlsplit(value)
    try:
        valid = (u.scheme == "https" and u.hostname is not None and
                 any(u.hostname.endswith(suffix) for suffix in _HOST_SUFFIXES) and
                 not u.username and not u.password and u.port in (None, 443) and
                 u.path in ("", "/") and not u.query and not u.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise ProviderError("Colab 返回了无法验证的运行时地址。")
    return f"https://{u.hostname}"


def _safe_id(value: Any) -> str:
    if not isinstance(value, str) or not _REMOTE_ID.fullmatch(value):
        raise ProviderError("Colab 返回了无效的实例标识。")
    return value


def _probe_script(marker: str) -> str:
    return f"""
import errno, socket, threading, time
def _bc_listen():
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind(('127.0.0.1', 8188))
        listener.listen(3)
    except OSError as error:
        listener.close()
        if error.errno != errno.EADDRINUSE:
            raise
        print('BC_PORT_BUSY', flush=True)
        return
    def serve():
        deadline = time.monotonic() + 15
        with listener:
            while time.monotonic() < deadline:
                try:
                    listener.settimeout(max(0.01, deadline - time.monotonic()))
                    conn, _ = listener.accept()
                except OSError:
                    return
                try:
                    with conn:
                        conn.settimeout(3)
                        request = b''
                        while len(request) < 4:
                            chunk = conn.recv(4 - len(request))
                            if not chunk:
                                break
                            request += chunk
                        if request == b'ping':
                            listener.close()
                            conn.sendall({marker.encode()!r})
                            return
                except OSError:
                    if listener.fileno() == -1:
                        return
    threading.Thread(target=serve, daemon=True).start()
    print('BC_PROBE_READY', flush=True)
_bc_listen()
"""


def _argument_port(value: int) -> int:
    if type(value) is not int or not 1024 <= value <= 65535:
        raise ProviderError("推理端口必须是 1024–65535 的整数。")
    return value


def _expires_in(proxy: dict) -> float:
    try:
        return time.time() + max(0, int(proxy["tokenExpiresInSeconds"]))
    except (KeyError, ValueError, TypeError, OverflowError):
        return time.time() + 300


class ColabProvider:
    def __init__(self, auth: AuthManager, state_dir: Path, *, client: httpx.AsyncClient | None = None, proxy_setting=lambda:""):
        self.auth = auth
        self.state_dir = Path(state_dir)
        self._proxy_setting = proxy_setting
        self._http = client if client is not None else ExternalHttp(httpx.Timeout(30.0, connect=15.0), proxy_setting)
        self._owns_http = client is None
        self._runtime: Runtime | None = None
        # Only a response to our randomly generated nbh can establish ownership.
        self._pending_request: dict[str, str] | None = None
        self._owned_endpoint: str | None = None
        self._release_at: float | None = None
        self._pin_temp: tempfile.TemporaryDirectory | None = None
        self._uncertain_until: float | None = None
        self._draining_posts: set[asyncio.Task] = set()
        self._releasing: asyncio.Task | None = None
        self._cancel_cleanup = False
        self._progress_cb = None
        self._account_cb = None
        self._account_epoch = 0
        self._generation = 0
        self._kernel_ids: dict[str, str] = {}
        self._kernel_locks = {"worker": asyncio.Lock(), "mount": asyncio.Lock(), "telemetry": asyncio.Lock()}
        self._forward_lock = asyncio.Lock()
        self._tunnel: asyncio.subprocess.Process | None = None
        self._tunnel_relay: ssh_transport.Relay | None = None
        self._tunnel_pair: tuple[int, int] | None = None
        self._forward_generation: int | None = None
        self._forward_after_ns = 0
        self._ssh_processes: set[asyncio.subprocess.Process] = set()
        self._relay_tasks: set[asyncio.Task] = set()
        self._identity_lock = asyncio.Lock()
        self._key_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._known_identity: tuple[str, Path] | None = None
        self._known_host_key_algos: str = "ssh-ed25519"
        self._last_cu: tuple[float, float] | None = None
        self._last_cu_at: float = 0.0

    @property
    def ready(self) -> bool:
        return self.auth.ready and all(runtime_tools.executable(cmd) for cmd in ("ssh", "ssh-keygen"))

    def _current(self) -> Runtime:
        if self._runtime is None:
            raise ProviderError("Colab 实例尚未连接。")
        return self._runtime

    def set_observers(self, *, progress=None, account=None) -> None:
        self._progress_cb, self._account_cb = progress, account

    async def _progress(self, message: str) -> None:
        if self._progress_cb is not None:
            await self._progress_cb(message)

    async def _access_token(self) -> str:
        # gcloud refresh on Windows can itself take 45s. It does not consume
        # the unrelated allocation/read timeout, nor indicate the POST ran.
        try:
            async with asyncio.timeout(_AUTH_REFRESH_TIMEOUT):
                return await self.auth.access_token()
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError("刷新 Google 授权超时；本次 Colab HTTP 请求尚未发送。") from None

    async def _request_google(
        self, method: str, path: str, *, public: bool = False, params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None, files: dict | None = None, timeout: float = _CONTROL_TIMEOUT, bearer: str | None = None,
    ) -> httpx.Response:
        query = dict(params or {})
        if not public:
            query["authuser"] = "0"
        token = bearer if bearer is not None else await self._access_token()
        try:
            # Also bound the complete HTTP exchange (not just each httpx phase).
            async with asyncio.timeout(timeout):
                h = {"Authorization": f"Bearer {token}", "Accept": "application/json",
                     "X-Colab-Client-Agent": _AGENT, **(headers or {})}
                return await self._http.request(
                    method, (_PUBLIC if public else _COLAB) + path, params=query, headers=h,
                    # Official CLI 0.8.1 sends data=b"{}" (411 workaround), not JSON.
                    files=files, content=b"{}" if method == "POST" and files is None else None,
                    timeout=timeout,
                )
        except (httpx.TimeoutException, TimeoutError):
            raise GoogleError("请求 Google Colab 超时（本地超时，未收到 HTTP 状态）。",
                              504, retryable=True, ambiguous=True) from None
        except httpx.HTTPError:
            raise GoogleError("无法安全连到 Google Colab，请检查系统代理或 HTTP(S) 代理。",
                              502, retryable=False, ambiguous=True) from None

    async def _google(
        self, method: str, path: str, **options: Any,
    ) -> Any:
        r = await self._request_google(method, path, **options)
        if r.status_code == 404 and path.startswith("/tun/m/unassign/"):
            return None  # The exact endpoint to be released is already gone.
        if 300 <= r.status_code < 400:
            raise ProviderError("Google 返回了意外的重定向，未转发授权信息。")
        if r.is_error:
            body = None
            if len(r.content) <= 64 * 1024:
                with suppress(ProviderError):
                    body = google_json(r)
            raise checked_error(body, r.status_code, check_outcome=True) from None
        raw = google_json(r) if r.content.strip() else {}
        err = checked_error(raw, r.status_code, check_outcome=(path == "/tun/m/assign" or
                                                           path.startswith("/tun/m/unassign/")))
        if err:
            raise err
        if path.startswith("/tun/m/unassign/") and (
            not isinstance(raw, dict) or (method == "POST" and raw.get("success", True) is not True)
        ):
            raise ProviderError("Google 未确认释放实例；请重试断开。")
        return raw

    async def _cu_info(self) -> tuple[dict, tuple[float, float]]:
        epoch = self._account_epoch
        raw = await self._google("GET", "/tun/m/ccu-info", timeout=_CONTROL_TIMEOUT)
        try:
            rem, rate = float(raw["currentBalance"]), float(raw["consumptionRateHourly"])
            if not 0 <= rem < float("inf") or not 0 <= rate < float("inf"):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ProviderError("无法核实 Google Colab 的计算单元余额。") from None
        if epoch != self._account_epoch:
            raise ProviderError("Google 账号已切换，请重新读取余额。")
        self._last_cu = (rem, rate)
        self._last_cu_at = time.monotonic()
        if self._account_cb is not None:
            await self._account_cb(self._last_cu)
        return raw, (rem, rate)

    async def _cu(self) -> tuple[float, float]:
        return (await self._cu_info())[1]

    def clear_account_cache(self) -> None:
        self._release_at = None
        self._account_epoch += 1
        self._last_cu = None
        self._last_cu_at = 0.0

    async def account_cu(self, *, max_age: float = 20.0) -> tuple[float, float] | None:
        """Read the last balance or refresh it without allocating hardware."""
        if self._last_cu is not None and (time.monotonic() - self._last_cu_at) < max_age:
            return self._last_cu
        try:
            auth_status = await self.auth.status()
            if not auth_status.get("authenticated"):
                self.clear_account_cache()
                return None
            return await self._cu()
        except Exception:
            return self._last_cu

    async def _preflight(self, gpu: str) -> None:
        raw, (rem, rate) = await self._cu_info()
        if rem <= 0 and (gpu != "T4" or rate != 0):
            raise ProviderError("没有可用 Colab 计算单元；未申请实例。")
        # 0.8.1 guarantees only balance/rate/count. Do not interpret an
        # unrecognized eligibility representation as an authoritative empty list.
        def gpu_list(field):
            data = raw.get(field)
            if not isinstance(data, list):
                return None
            result = set()
            for item in data:
                name = item.get("accelerator", item.get("gpu")) if isinstance(item, dict) else item
                if not isinstance(name, str) or name.upper() not in (_GPU_TYPES | {"A100"}):
                    return None
                result.add(name.upper())
            return result
        allowed, denied = gpu_list("eligibleGpus"), gpu_list("ineligibleGpus")
        accel = _GPU_MAP.get(gpu, gpu)
        matching = {gpu, accel}
        if gpu == "AUTO":
            excluded = allowed is not None and not (allowed - (denied or set()))
        else:
            excluded = bool(matching & (denied or set())) or (allowed is not None and not matching & allowed)
        if excluded:
            raise ProviderError(f"Google 的可用资格列表不包含所选 {gpu}；未申请实例，请换卡。", status_code=409)
        num = await self._assignment_count(raw)
        # 刚释放时账号计数与实例列表可能尚未同步。只等待，不接管列表中的实例。
        if self._release_at is not None and time.monotonic() - self._release_at < 90 and (num or rate):
            for delay in (1, 2, 4):
                await self._progress("上一次释放已提交，正在等 Colab 更新实例和计费状态。无需取消。")
                await asyncio.sleep(delay)
                raw, (rem, rate) = await self._cu_info()
                num = await self._assignment_count(raw)
                if not num and not rate:
                    break
            if rem <= 0 and (gpu != "T4" or rate != 0):
                raise ProviderError("没有可用 Colab 计算单元；未申请实例。")
        if rem == 0:
            await self._progress("当前无可用 CU，仅申请标准 T4。能否使用免费额度取决于 Google，请核对实际费率。")
        await self._progress(f"已核验 CU 余额 {rem:.2f}、账号消耗率 {rate:.2f}/小时、现有实例 {num} 个。")
        if num:
            # This is our single-runtime safety policy, not a claim about Google's quota.
            raise ProviderError(f"账号已有 {num} 个实例，当前费率 {rate:g} CU/小时。未申请新卡。"
                                "请在 Colab 管理会话中核对，未释放任何已有实例。", status_code=409)
        if rate:
            raise ProviderError(f"实例列表为空，账号仍报告 {rate:g} CU/小时。已暂停申请，请稍后再试。", status_code=409)
        self._release_at = None

    async def _assignment_count(self, raw: dict) -> int:
        rows = await self._google("GET", "/tun/m/assignments", timeout=_CONTROL_TIMEOUT)
        count = raw.get("assignmentsCount", 0)
        if (not isinstance(rows, dict) or not isinstance(rows.get("assignments"), list)
                or type(count) is not int or count < 0):
            raise ProviderError("无法核对已有 Colab 实例；为避免重复计费，未申请新实例。")
        return max(len(rows["assignments"]), count)

    def _remember_endpoint(self, raw: Any) -> bool:
        if not isinstance(raw, dict) or "endpoint" not in raw:
            return False
        self._owned_endpoint = _safe_id(raw["endpoint"])
        self._pending_request = None
        self._uncertain_until = None
        return True

    async def _allocate(self, gpu: str, high_mem: bool) -> Runtime:
        if gpu not in _GPU_TYPES:
            raise ProviderError("不支持所选 GPU 类型。")
        params = {"nbh": str(uuid.uuid4()).replace("-", "_") + "." * 8, "variant": "GPU"}
        accel = _GPU_MAP.get(gpu, gpu)
        if accel != "AUTO":
            params["accelerator"] = accel
        # Match pinned CLI 0.8.1 resolve_assign_shape for the GPU set; L4 is fixed-shape.
        if high_mem and accel != "L4":
            params["shape"] = "hm"
        path = "/tun/m/assign"

        async def prepare():
            try:
                response = await self._google("GET", path, params=params, timeout=_CONTROL_TIMEOUT)
            except GoogleError as err:
                if not err.unexplained_503:
                    raise
                await self._progress("读取原申请时收到 HTTP 503，2 秒后只重查状态，不提交新申请。")
                await asyncio.sleep(2)
                response = await self._google("GET", path, params=params, timeout=_CONTROL_TIMEOUT)
            if not isinstance(response, dict) or response.get("nbh", params["nbh"]) != params["nbh"]:
                raise ProviderError("Google 未确认本次实例申请标识。")
            return response

        assign_timeout = _timeout_setting("BETTERCOLAB_ASSIGN_TIMEOUT", 60.0, 600.0)

        def uncertain():
            # 在途请求尚无结果时，只保留短暂确认窗口以防漏关计费，避免长时间锁死断开。
            self._uncertain_until = time.monotonic() + _timeout_setting(
                "BETTERCOLAB_UNCERTAIN_GRACE", _UNCERTAIN_CONFIRM_SECONDS, 60.0
            )

        def accept(res):
            if not isinstance(res, dict) or res.get("nbh", params["nbh"]) != params["nbh"]:
                uncertain()
                raise ProviderError("Google 未确认本次实例申请标识。")
            if not self._remember_endpoint(res):
                uncertain()
            return res

        def drain(task):
            self._draining_posts.discard(task)
            if not task.cancelled():
                # A transport may finish despite cancellation. Its result
                # must never reassign a released endpoint or a later nbh.
                with suppress(Exception):
                    result = task.result()
                    if self._pending_request is params:
                        accept(result)

        async def reconcile_503(err, elapsed, attempt, last):
            # 列表本身不能证明归属。读取账号前后都核对原申请，避免错过迟到的实例。
            wait_for_late = attempt > 0 or elapsed >= _SLOW_ASSIGN_SECONDS
            uncertain()
            if not last and wait_for_late:
                self._uncertain_until = max(self._uncertain_until, time.monotonic() + _ASSIGN_BACKOFF[attempt])
            try:
                result = await prepare()
                if self._remember_endpoint(result):
                    return result
                if wait_for_late:
                    remaining = self._uncertain_until - time.monotonic()
                    await self._progress(
                        f"{gpu} 第 {attempt+1} 次申请耗时 {elapsed:.1f} 秒，收到 HTTP 503。"
                        f"正在核对迟到的实例和计费，约 {max(0, math.ceil(remaining))} 秒，可取消。")
                    if remaining > 2:
                        await asyncio.sleep(2)
                        result = await prepare()
                        if self._remember_endpoint(result):
                            return result
                    await asyncio.sleep(max(0, self._uncertain_until - time.monotonic()))
                else:
                    await asyncio.sleep(0.8)
                account, (balance, rate) = await self._cu_info()
                if type(account.get("assignmentsCount")) is not int:
                    raise ProviderError("实例计数缺失。")
                count = await self._assignment_count(account)
                result = await prepare()
                if self._remember_endpoint(result):
                    return result
                if not isinstance(result.get("token"), str) or not result["token"]:
                    raise ProviderError()
            except ProviderError:
                raise ProviderError(f"{err} 未能核对本次申请的状态，请检查 Colab 管理会话和计费。",
                                    status_code=503) from None
            if count or rate:
                raise ProviderError(f"HTTP 503。账号显示 {count} 个实例，费率 {rate:g} CU/小时。"
                                    "本次申请归属尚未确认，已停止重试，请核对 Colab 管理会话。", status_code=503)
            if last:
                self._pending_request = None
                self._uncertain_until = None
                reason = ("连续两次 HTTP 503" if attempt == 1 else f"连续 {attempt+1} 次 HTTP 503") if previous_503 else "HTTP 503"
                await self._progress("分配后核对完成，云端 0 个实例，0 CU/小时。")
                raise AllocationEmpty(
                    f"这次没拿到 {gpu}（{reason}）。云端 0 个实例，0 CU/小时。"
                    "请换卡或稍后再试，无需重置。"
                    + (f" {err}" if "status=" in str(err) else ""), status_code=503)
            if balance <= 0 and gpu != "T4":
                raise ProviderError("没有可用 Colab 计算单元，已停止重试。")
            return result

        previous_503 = False
        raw = await prepare()
        if not self._remember_endpoint(raw):
            limit = 2
            for attempt in range(1 + len(_ASSIGN_BACKOFF)):
                xsrf = raw.get("token")
                if not isinstance(xsrf, str) or not xsrf:
                    raise ProviderError("Google Colab 未确认实例申请。")
                # Do not start a mutation after cancellation during a slow
                # credential refresh. Once submitted, preserve its nbh.
                bearer = await self._access_token()
                self._pending_request = params
                started = time.monotonic()
                post = asyncio.create_task(self._google("POST", path, params=params, bearer=bearer,
                                           headers={"X-Goog-Colab-Token": xsrf}, timeout=assign_timeout))
                try:
                    raw = accept(await asyncio.shield(post))
                    break
                except asyncio.CancelledError:
                    # Even a transport error that arrives during grace cannot
                    # establish whether an already submitted mutation committed.
                    uncertain()
                    try:
                        await asyncio.wait({post}, timeout=_ASSIGN_CANCEL_GRACE)
                    finally:
                        if post.done():
                            drain(post)
                        else:
                            self._draining_posts.add(post)
                            post.add_done_callback(drain)
                            post.cancel()  # stop local I/O; never infer a remote rollback
                    raise
                except GoogleError as err:
                    if err.ambiguous:
                        uncertain()
                    if not err.retryable and not err.ambiguous:
                        if self._uncertain_until is None:
                            self._pending_request = None
                        raise
                    elapsed = time.monotonic() - started
                    await self._progress(f"{err} 正在只读核对本次申请。")
                    if err.unexplained_503:
                        if attempt == 0 and elapsed >= _SLOW_ASSIGN_SECONDS:
                            limit = 1 + len(_ASSIGN_BACKOFF)
                        # Fast failures or a different class of error must not
                        # inherit additional attempts from a previous timeout.
                        if elapsed < _SLOW_ASSIGN_SECONDS:
                            limit = min(limit, 2)
                        raw = await reconcile_503(err, elapsed, attempt, attempt + 1 >= limit)
                        if self._owned_endpoint:
                            break
                        previous_503 = True
                        await self._progress(f"未拿到 {gpu}，云端 0 个实例，0 CU/小时。"
                                             f"使用同一申请标识重试 {gpu}（第 {attempt+2}/{limit} 次），可取消。")
                        continue
                    try:
                        raw = await prepare()
                    except ProviderError:
                        raise ProviderError(f"{err} 未能核对本次申请的状态；请重试断开并检查 Colab 管理会话。",
                                            status_code=err.status_code) from None
                    if self._remember_endpoint(raw):
                        break
                    if self._uncertain_until is None and isinstance(raw.get("token"), str) and raw["token"]:
                        self._pending_request = None
                    if attempt or not err.retryable:
                        raise
                    await self._progress("Google 暂未确认原申请，已核对同一申请标识。仅重试一次，不换卡或并行申请。")
                    await asyncio.sleep(0.4)
                except ProviderError:
                    uncertain()
                    raise
        try:
            endpoint = _safe_id(raw["endpoint"])
            proxy = raw["runtimeProxyInfo"]
            proxy_token = proxy["token"]
            accelerator = str(raw.get("accelerator", accel))
            if not isinstance(proxy_token, str) or not proxy_token or len(proxy_token) > 10000:
                raise ValueError
            origin = _origin(proxy["url"])
        except (KeyError, TypeError, ValueError):
            raise ProviderError("Google Colab 实例缺少有效的连接信息。") from None
        return Runtime(endpoint, origin, proxy_token, accelerator, gpu, _expires_in(proxy))

    async def _refresh(self, runtime: Runtime) -> None:
        # Prefer the official public listing. Older entitlement clients expose
        # the first-party tunnel listing used by the CLI instead.
        with suppress(ProviderError):
            raw = await self._google("GET", "/v1beta/runtimes", public=True)
            for r in (raw or {}).get("runtimes", []):
                info = r.get("connectionInfo", {})
                if (info.get("endpoint") or r.get("name", "").removeprefix("runtimes/")) == runtime.endpoint:
                    if _origin(info.get("url")) == runtime.origin and isinstance(info.get("token"), str):
                        runtime.proxy_token = info["token"]
                        try:
                            runtime.token_expires_at = datetime.fromisoformat(
                                info["expireTime"].replace("Z", "+00:00")
                            ).timestamp()
                        except (KeyError, ValueError, AttributeError):
                            runtime.token_expires_at = time.time() + 300
                        return
        raw = await self._google("GET", "/tun/m/assignments")
        for r in (raw or {}).get("assignments", []):
            if r.get("endpoint") == runtime.endpoint:
                info = r.get("runtimeProxyInfo", {})
                if _origin(info.get("url")) == runtime.origin and isinstance(info.get("token"), str):
                    runtime.proxy_token = info["token"]
                    runtime.token_expires_at = _expires_in(info)
                    return
        raise ProviderError("原 Colab 实例不可用，或已被 Google 回收。")

    async def _ensure_runtime_token(self, runtime: Runtime) -> None:
        async with self._refresh_lock:
            if runtime.token_expires_at < time.time() + 45:
                await self._refresh(runtime)

    async def _release(self, runtime: Runtime) -> None:
        await self._release_endpoint(runtime.endpoint)

    async def _release_endpoint(self, endpoint: str) -> None:
        path = "/tun/m/unassign/" + _safe_id(endpoint)
        info = await self._google("GET", path)
        if info is None:  # 404: already gone
            return
        csrf = info.get("token")
        if not isinstance(csrf, str) or not csrf:
            raise ProviderError("Google 未确认释放实例；请重试断开。")
        await self._google("POST", path, headers={"X-Goog-Colab-Token": csrf}, timeout=_CONTROL_TIMEOUT)

    async def _kernel_id(self, runtime: Runtime, slot: str) -> str:
        if slot in self._kernel_ids:
            return self._kernel_ids[slot]
        r = await self._http.post(
            f"{runtime.origin}/api/kernels",
            params={"colab-runtime-proxy-token": runtime.proxy_token},
            headers={"X-Colab-Client-Agent": _AGENT, "X-Colab-Runtime-Proxy-Token": runtime.proxy_token},
            json={"name": "python3"},
        )
        r.raise_for_status()
        kernel = r.json().get("id")
        if not isinstance(kernel, str) or not _KERNEL_ID.fullmatch(kernel):
            raise ProviderError("Google 未返回有效的 Colab Python 内核。")
        self._kernel_ids[slot] = kernel
        return kernel

    @staticmethod
    def _message(kind: str, channel: str, session: str, content: dict, parent: dict | None = None) -> dict:
        return {
            "header": {
                "msg_id": uuid.uuid4().hex, "username": "bettercolab", "session": session,
                "date": datetime.now(timezone.utc).isoformat(), "msg_type": kind, "version": "5.3",
            },
            "parent_header": parent or {}, "metadata": {}, "content": content, "channel": channel,
        }

    async def _drive_authorize(self, runtime: Runtime, confirmation: DriveConfirmation | None = None) -> None:
        await authorize_drive(_safe_id(runtime.endpoint), self._request_google,
                              self.auth.approve_drive, self._progress, confirmation)
        await self._progress("正在等待内核确认 Google Drive 挂载结果。")

    async def _execute(
        self, source: str, *, slot: str, timeout: float,
        on_line: Callable[[str], Awaitable[None]] | None = None, allow_drive: bool = False,
        confirmation: DriveConfirmation | None = None,
    ) -> str:
        runtime = self._current()
        session = uuid.uuid4().hex
        generation = self._generation
        result: list[str] = []
        partial = ""
        result_size = 0
        async with self._kernel_locks[slot]:
            worker_interrupted = False
            try:
                async with asyncio.timeout(max(1.0, min(timeout, _MAX_RUN_TIMEOUT))):
                    for attempt in range(2):
                        result: list[str] = []
                        partial = ""
                        result_size = 0
                        if generation != self._generation or self._runtime is not runtime:
                            raise ProviderError("原实例已变化，停止重试。")
                        sent = False
                        sending = False
                        try:
                            await self._ensure_runtime_token(runtime)
                            try:
                                kid = await self._kernel_id(runtime, slot)
                            except httpx.HTTPStatusError as exc:
                                if exc.response.status_code not in (401, 403):
                                    raise
                                await self._refresh(runtime)
                                kid = await self._kernel_id(runtime, slot)
                            headers = {"X-Colab-Client-Agent": _AGENT, "X-Colab-Runtime-Proxy-Token": runtime.proxy_token}
                            params = {"session_id": session, "colab-runtime-proxy-token": runtime.proxy_token}
                            wire = f"wss://{urlsplit(runtime.origin).hostname}/api/kernels/{kid}/channels?{urlencode(params)}"
                            # Jupyter's default text protocol, without v1 binary subprotocol.
                            async with ws_connect(wire, additional_headers=headers, proxy=ws_proxy(wire,self._proxy_setting()), open_timeout=35 if slot == "worker" else 20, close_timeout=2,
                                                  max_size=16 * 1024 * 1024) as ws:
                                req = self._message("execute_request", "shell", session, {
                                    "code": source, "silent": False, "store_history": False,
                                    "user_expressions": {}, "allow_stdin": allow_drive, "stop_on_error": True,
                                })
                                mid = req["header"]["msg_id"]
                                # 进入发送阶段后结果可能不确定，不能重放部署、下载或启动脚本。
                                sending = True
                                await ws.send(json.dumps(req))
                                sent = True
                                replied = False
                                idle = False
                                error_name = ""
                                while not (replied and idle):
                                    if generation != self._generation:
                                        raise ProviderError("Colab 实例已切换，终止旧任务。")
                                    if replied:
                                        try:
                                            frame = await asyncio.wait_for(ws.recv(), timeout=_IDLE_GRACE_SECONDS)
                                        except TimeoutError:
                                            # 已收到 execute_reply，仅尾部 status: idle 丢失时直接结束等待
                                            break
                                    else:
                                        frame = await ws.recv()
                                    if isinstance(frame, bytes):
                                        # No binary buffers are needed for text-only management traffic.
                                        continue
                                    event = json.loads(frame)
                                    parent = event.get("parent_header", {})
                                    kind = event.get("msg_type", event.get("header", {}).get("msg_type"))
                                    content = event.get("content", {})
                                    if kind == "status" and content.get("execution_state") in ("dead", "restarting"):
                                        self._kernel_ids.pop(slot, None)
                                        raise _KernelNotReady("Colab Python 内核已重启或中断。")
                                    if allow_drive and kind == "colab_request" and content.get("request", {}).get("authType") == "dfs_ephemeral":
                                        if parent.get("msg_id") not in (None, mid):
                                            continue
                                        colab_id = event.get("metadata", {}).get("colab_msg_id")
                                        if not colab_id:
                                            raise ProviderError("Colab Drive 请求中缺少授权关联标识。")
                                        await self._drive_authorize(runtime, confirmation)
                                        await ws.send(json.dumps(self._message(
                                            "input_reply", "stdin", session,
                                            {"value": {"type": "colab_reply", "colab_msg_id": colab_id}},
                                            event.get("header", {}),
                                        )))
                                        continue
                                    if parent.get("msg_id") != mid:
                                        continue
                                    if kind == "stream" and content.get("name") == "stdout":
                                        chunk = content.get("text", "")
                                        if not isinstance(chunk, str):
                                            continue
                                        result_size += len(chunk)
                                        if result_size > 16 * 1024 * 1024:
                                            raise ProviderError("Colab 命令输出过长。")
                                        result.append(chunk)
                                        if on_line is not None:
                                            lines = (partial + chunk).split("\n")
                                            partial = lines.pop()
                                            for line in lines:
                                                await on_line(line.rstrip("\r"))
                                    elif kind in ("error", "execute_reply"):
                                        if content.get("status") not in (None, "ok") or kind == "error":
                                            name = str(content.get("ename", "RuntimeError"))
                                            error_name = name if name in {
                                                "ValueError", "PermissionError", "FileNotFoundError", "OSError",
                                                "ImportError", "ModuleNotFoundError", "RuntimeError", "AssertionError",
                                                "TimeoutError", "MemoryError", "InterruptedError"
                                            } else "RuntimeError"
                                        if kind == "execute_reply":
                                            replied = True
                                    elif kind == "status" and content.get("execution_state") == "idle":
                                        idle = True
                                if error_name:
                                    raise ProviderError(f"Colab 远端 Python 命令失败（{error_name}）。")
                                if on_line is not None and partial:
                                    await on_line(partial.rstrip("\r"))
                            break
                        except (TimeoutError, asyncio.CancelledError) as exc:
                            if slot == "worker" and not sending and isinstance(exc, TimeoutError):
                                if attempt == 0:
                                    await self._progress("工作内核握手超时，命令尚未发送，正在原实例重连。")
                                    await asyncio.sleep(_KERNEL_RETRY_DELAY)
                                    continue
                                raise _KernelNotReady("工作内核握手超时，命令尚未发送。请在当前实例重试。") from None
                            # A transport timeout does not establish kernel death.
                            # Reuse it until the server confirms 404/410/dead.
                            if sent and slot != "telemetry" and self._runtime is runtime and (kid := self._kernel_ids.get(slot)):
                                with suppress(Exception):
                                    resp = await asyncio.shield(self._http.post(
                                        f"{runtime.origin}/api/kernels/{kid}/interrupt",
                                        params={"colab-runtime-proxy-token": runtime.proxy_token},
                                        headers={"X-Colab-Client-Agent": _AGENT,
                                                 "X-Colab-Runtime-Proxy-Token": runtime.proxy_token},
                                        timeout=4,
                                    ))
                                    worker_interrupted = resp.is_success
                            if isinstance(exc, asyncio.CancelledError):
                                raise
                            if slot == "telemetry":
                                raise _KernelNotReady("Colab Python 内核暂未及时响应。") from None
                            if slot == "worker" and (not sent or not worker_interrupted):
                                self._kernel_ids.pop("worker", None)
                            if slot == "worker" and not sent:
                                raise ProviderError("发送远端命令时超时，执行状态未知；未自动重发。") from None
                            raise ProviderError("Colab 远端任务超时，已请求中断对应的 Python 内核。") from None
                        except _KernelNotReady as exc:
                            err = exc
                        except (httpx.HTTPStatusError, InvalidStatus) as exc:
                            status = exc.response.status_code
                            if isinstance(exc, InvalidStatus) and status in (401, 403) and not sent:
                                await self._refresh(runtime)
                                err = _KernelNotReady("Colab 运行时令牌已刷新，正在重连内核。")
                            elif status in _TRANSIENT_KERNEL_HTTP:
                                err = _KernelNotReady(f"Colab Python 内核暂不可用（HTTP {status}）。")
                            elif isinstance(exc, InvalidStatus) and status in (404, 410):
                                # The server no longer knows this Jupyter kernel, not a
                                # reason to allocate a second VM.
                                self._kernel_ids.pop(slot, None)
                                err = _KernelNotReady("Colab Python 内核正在重新就绪。")
                            else:
                                raise ProviderError(f"Colab Python 内核拒绝当前请求（HTTP {status}）。") from None
                        except ConnectionClosedError as exc:
                            # Do not classify an explicit policy/protocol rejection (e.g.
                            # close code 1008) as normal VM startup.
                            if exc.rcvd is None or exc.rcvd.code in (1001, 1006, 1011, 1012, 1013, 1014):
                                err = _KernelNotReady("Colab Python 内核连接暂时中断。")
                            else:
                                raise ProviderError("Colab Python 内核拒绝了 WebSocket 会话。") from None
                        except httpx.ConnectError as exc:
                            # ConnectError may also mean invalid TLS or proxy settings;
                            # retry only a recognized short-lived network readiness failure.
                            cause = exc.__cause__
                            while cause is not None:
                                if isinstance(cause, (ConnectionRefusedError, ConnectionResetError, TimeoutError)):
                                    err = _KernelNotReady("Colab Python 内核连接暂时中断。")
                                    break
                                cause = cause.__cause__
                            else:
                                raise ProviderError("Colab Python 内核连接失败；请检查网络代理与运行时。") from None
                        except (httpx.TimeoutException, httpx.ReadError, httpx.WriteError,
                                ConnectionResetError, ConnectionRefusedError):
                            err = _KernelNotReady("Colab Python 内核连接暂时中断。")
                        except (httpx.HTTPError, WebSocketException, OSError, ValueError, TypeError, AttributeError):
                            raise ProviderError("Colab Python 内核连接失败；请检查实例是否仍在线。") from None
                        if not sending and slot != "telemetry" and attempt == 0:
                            await asyncio.sleep(_KERNEL_RETRY_DELAY)
                            continue
                        raise err from None
            except TimeoutError:
                if slot == "telemetry":
                    raise _KernelNotReady("Colab Python 内核暂未及时响应。") from None
                if slot == "worker" and not sending:
                    raise _KernelNotReady("工作内核连接超时，命令尚未发送。请在当前实例重试。") from None
                if slot == "worker" and not worker_interrupted:
                    self._kernel_ids.pop("worker", None)
                raise ProviderError("Colab 远端任务超时，已请求中断对应的 Python 内核。") from None
        return "".join(result)

    async def _warm_worker(self) -> None:
        # 新建 worker 内核后先跑一条短探针，确认 shell 与 iopub ZMQ 通道均已畅通再发长耗时任务
        for attempt in range(3):
            try:
                out = await self._execute(
                    "print('BETTERCOLAB_WORKER_READY', flush=True)",
                    slot="worker",
                    timeout=_WORKER_WARMUP_TIMEOUT,
                )
                if "BETTERCOLAB_WORKER_READY" in out.splitlines():
                    return
            except _KernelNotReady:
                pass
            except ProviderError:
                if attempt >= 2:
                    break
            self._kernel_ids.pop("worker", None)
            if attempt < 2:
                await asyncio.sleep(_KERNEL_RETRY_DELAY)
        raise ProviderError("Colab 远端工作内核启动未就绪，请重试。")

    async def run(
        self, script: str, *, timeout: float = 60.0,
        on_line: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        if "worker" not in self._kernel_ids:
            await self._warm_worker()
        return await self._execute(script, slot="worker", timeout=timeout, on_line=on_line)

    async def read_job_receipt(self, output, key):
        """Fetch just the atomic JSON file without occupying the execution kernel."""
        import base64
        if (not re.fullmatch(r"/content/BetterColab/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+/runs/[a-f0-9]{32}/output", output)
                or ".." in PurePosixPath(output).parts or not re.fullmatch("[0-9a-f]{32}", key)):
            raise ValueError("非法回执路径。")
        runtime = self._current()
        epoch = self._generation
        await self._ensure_runtime_token(runtime)
        if epoch != self._generation or self._runtime is not runtime:
            raise ProviderError("实例已变化。")
        response = await self._http.get(
            f"{runtime.origin}/api/contents{output}/bc-{key}.json",
            headers={"X-Colab-Client-Agent": _AGENT, "X-Colab-Runtime-Proxy-Token": runtime.proxy_token},
            params={"authuser": "0", "colab-runtime-proxy-token": runtime.proxy_token, "format":"text"},
            timeout=12)
        if epoch != self._generation or self._runtime is not runtime:
            raise ProviderError("实例已变化。")
        response.raise_for_status()
        if len(response.content) > 65536:
            raise ValueError("回执过大。")
        raw = response.json()
        if not isinstance(raw, dict) or not isinstance(raw.get("content"), str):
            raise ValueError("回执内容无效。")
        content = raw["content"]
        if raw.get("format") == "base64":
            content = base64.b64decode("".join(content.split()), validate=True)
        elif raw.get("format") not in (None, "text"):
            raise ValueError("回执格式无效。")
        return json.loads(content)

    async def _mount(self, confirmation: DriveConfirmation | None = None) -> None:
        output = await self._execute(
            "import os\nfrom google.colab import drive\ndrive.mount('/content/drive')\n"
            "if not (os.path.ismount('/content/drive') and os.path.isdir('/content/drive/MyDrive')):\n"
            "    raise PermissionError('Drive mount missing')\n"
            "print('BETTERCOLAB_DRIVE_READY', flush=True)",
            slot="mount", timeout=210.0, allow_drive=True, confirmation=confirmation,
            on_line=None,
        )
        if "BETTERCOLAB_DRIVE_READY" not in output.splitlines():
            raise ProviderError("远端没有确认 Google Drive 已挂载。")
        self.auth.drive_mounted = True

    def _pin_directory(self) -> Path:
        return Path(self._pin_temp.name) if self._pin_temp else getattr(self, "_pin_root", self.state_dir) / "ssh"

    def _check_pin_directory(self) -> None:
        """抢卡前检查探测文件的实际读写路径。备用目录只保存本次会话的主机公钥。"""
        primary = self.state_dir / "ssh"
        def check(folder):
            if folder.is_symlink() or folder.resolve().parent != folder.parent.resolve():
                raise ProviderError("SSH 记录目录指向其他位置，已停止申请。")
            ssh_transport._verify_probe_writable(folder / f".probe-check-{secrets.token_hex(12)}.known_hosts")
        from .config import work_dirs, probe_dir
        self._storage_errors = []
        self._pin_root = self.state_dir
        for state in work_dirs(self.state_dir):
            if state == self.state_dir:
                continue
            failure = probe_dir(state) or probe_dir(state / "ssh")
            if failure:
                self._storage_errors.append(failure)
                continue
            try:
                check(state / "ssh")
                self._pin_root = state
                return
            except OSError:
                continue
        try:
            check(primary)
            return
        except OSError:
            # 不将私钥移至临时目录。没有现成客户端身份时必须先修复原目录。
            if not all((primary / f"identity_ed25519{suffix}").is_file() for suffix in ("", ".pub")):
                raise ProviderError("本机 SSH 目录不可写，无法创建连接身份。请检查目录权限，尚未申请显卡。") from None
        try:
            self._pin_temp = tempfile.TemporaryDirectory(prefix="bettercolab-pin-", ignore_cleanup_errors=True)
            check(self._pin_directory())
        except OSError:
            raise ProviderError("本机 SSH 和临时目录不可写，请检查目录权限。未申请显卡。") from None

    async def connect(self, gpu_tier: str, high_mem: bool, *,
                      confirmation: DriveConfirmation | None = None) -> dict[str, Any]:
        if (self._runtime is not None or self._pending_request is not None or self._owned_endpoint
                or (self._releasing is not None and not self._releasing.done())):
            raise ProviderError("已有或尚待核对的 Colab 实例，请先断开。")
        if not all(runtime_tools.executable(cmd) for cmd in ("ssh", "ssh-keygen")):
            raise ProviderError("未发现 OpenSSH 客户端组件（ssh、ssh-keygen），请检查完整安装包。")
        if gpu_tier not in _GPU_TYPES:
            raise ProviderError("不支持所选 GPU 类型。")
        await self._progress("正在核验 CU、显卡资格与现有运行时。")
        await self._preflight(gpu_tier)
        handshake = False
        try:
            self._check_pin_directory()
            for failure in getattr(self, "_storage_errors", ()):
                await self._progress("SSH / 恢复目录预检受阻，已检查备用目录：" + failure)
            if self._pin_temp:
                await self._progress("本地记录目录只读，本次使用独立临时目录校验主机身份。请保持软件运行至成品回传。")
            await self._progress(f"正在向 Colab 请求分配 {gpu_tier}。")
            self._runtime = await self._allocate(gpu_tier, high_mem and gpu_tier != "T4")
            self._generation += 1
            await self._progress("已收到实例，正在等待内核并核实显卡。")
            # Reject a mismatched A100 variant rather than redeploying or silently
            # spending compute on uncontrolled allocation loops.
            gpu = await self._wait_first_stats()
            name, total = gpu.get("gpuName"), gpu.get("vramTotalGb")
            if not isinstance(name, str) or not name.strip():
                raise ProviderError("Google 没有分配请求的 GPU。")
            if type(total) not in (float, int) or not 0 < total < float("inf"):
                raise ProviderError("无法核实 Google 分配的 GPU 显存；未继续部署。")
            if gpu_tier in ("L4", "T4", "H100") and not re.search(r"\b" + gpu_tier + r"\b", name, re.I):
                raise ProviderError("Google 分配的 GPU 型号与选择不符，未继续部署。")
            if gpu_tier in ("A100_40G", "A100_80G"):
                good = ("A100" in name.upper() and
                        ((gpu_tier == "A100_40G" and 35 <= total < 60) or
                         (gpu_tier == "A100_80G" and total >= 70)))
                if not good:
                    raise ProviderError("Google 分配的 A100 显存规格与选择不符，未继续部署。")
            await self._progress("正在挂载 Google Drive。")
            await self._mount(confirmation)
            # Probe actual SSH forwarding now, not merely OpenSSH's local socket
            # readiness. A brief loopback listener on the remote kernel is enough.
            await self._progress("正在验证 SSH 回环隧道。")
            handshake = True
            await self._probe_forward()
            handshake = False
            await self._progress("正在读取实例与 Drive 初始监控。")
            return await self._wait_initial_telemetry()
        except (Exception, asyncio.CancelledError) as original:
            # Release the exact assignment, never other runtimes in the account.
            # If release fails, preserve Runtime for manual retry via disconnect().
            if isinstance(original, asyncio.CancelledError):
                self._cancel_cleanup = True
            had_instance = bool(self._owned_endpoint or self._runtime)
            try:
                await asyncio.shield(self.disconnect())
            except Exception:
                # Only provider-boundary errors are sanitized; never stringify
                # arbitrary HTTP/WebSocket exceptions (URLs can contain tokens).
                diagnostic = f"{original} " if isinstance(original, ProviderError) else ""
                raise ProviderError(
                    diagnostic + "Google 未确认释放本次申请；请点击断开重试并核对 Colab 管理会话，避免继续计费。",
                    status_code=getattr(original, "status_code", None),
                ) from None
            if had_instance and self._owned_endpoint is None and self._runtime is None:
                with suppress(Exception):
                    await self._progress("本次申请的实例已释放，未关闭账号中的其他会话。")
                if handshake and isinstance(original, ProviderError):
                    raise ReleasedAfterFailure(
                        f"已拿到 {gpu_tier}，SSH 回环失败，本次实例已释放。{original}",
                        status_code=original.status_code,
                    ) from None
            raise

    async def _wait_first_stats(self) -> dict[str, Any]:
        budget = _timeout_setting("BETTERCOLAB_KERNEL_READY_TIMEOUT", 120.0, 900.0)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    try:
                        return await self._stats(include_drive=False, timeout=min(30.0, deadline - loop.time()))
                    except _KernelNotReady:
                        await self._progress("实例仍在启动 Python 内核，继续等待…")
                        await asyncio.sleep(_KERNEL_RETRY_DELAY)
        except TimeoutError:
            raise ProviderError(f"已等待 {budget:g} 秒，Colab Python 内核仍未就绪。") from None

    async def _wait_initial_telemetry(self) -> dict[str, Any]:
        budget = _timeout_setting("BETTERCOLAB_TELEMETRY_READY_TIMEOUT", 60.0, 300.0)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    try:
                        # 保持零参调用 self.telemetry()，兼容单测对 telemetry 的零参替身
                        return await self.telemetry()
                    except _KernelNotReady:
                        await self._progress("SSH 隧道已就绪，正在等待实例与 Drive 监控响应…")
                        await asyncio.sleep(_KERNEL_RETRY_DELAY)
        except TimeoutError:
            raise ProviderError(f"已等待 {budget:g} 秒，实例与 Drive 监控仍未就绪。") from None

    async def _stats(self, *, include_drive: bool = True, timeout: float = 25.0) -> dict[str, Any]:
        code = """
import json, os, subprocess
data = {}
p = subprocess.run(['nvidia-smi', '--query-gpu=name,memory.total,memory.used,utilization.gpu',
                    '--format=csv,noheader,nounits'], capture_output=True, text=True)
if p.returncode == 0 and p.stdout.strip():
    name, size, used, compute = p.stdout.splitlines()[0].rsplit(',', 3)
    if compute.strip().isdigit() and 0 <= int(compute) <= 100:
        data["gpuUtilization"] = int(compute)
    data.update(gpuName=name.strip(), vramTotalGb=round(float(size)/1024,3),
                vramUsedGb=round(float(used)/1024,3))
with open('/proc/meminfo', 'r', encoding='ascii') as f:
    mem = {row[0].rstrip(':'): int(row[1]) for line in f if len(row := line.split()) > 1}
data.update(ramTotalGb=round(mem['MemTotal']/1048576,3),
            ramUsedGb=round((mem['MemTotal']-mem['MemAvailable'])/1048576,3))
if INCLUDE_DRIVE:
    assert os.path.ismount('/content/drive'), 'Drive mount missing'
    drive = os.statvfs('/content/drive')
    data.update(driveTotalGb=round(drive.f_blocks*drive.f_frsize/1073741824,3),
                driveUsedGb=round((drive.f_blocks-drive.f_bfree)*drive.f_frsize/1073741824,3))
print(json.dumps(data), flush=True)
"""
        raw = await self._execute(code.replace("INCLUDE_DRIVE", repr(include_drive)),
                                  slot="telemetry", timeout=timeout)
        try:
            data = json.loads(raw.strip().splitlines()[-1])
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (ValueError, IndexError):
            raise ProviderError("无法解析 Colab 监控指标。") from None

    async def telemetry(self) -> dict[str, Any]:
        rt = self._current()
        stats, credits = await asyncio.gather(self._stats(), self._cu())
        stats.update(gpuTier=rt.gpu_tier, cuRemaining=credits[0], cuBurnRatePerHour=credits[1])
        if self._tunnel_pair:
            stats["tunnelPort"] = self._tunnel_pair[1]
        return stats

    @staticmethod
    def _local_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    async def _key(self) -> tuple[Path, str]:
        path = self.state_dir / "ssh" / "identity_ed25519"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            proc = await asyncio.create_subprocess_exec(
                runtime_tools.required("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-f", str(path),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                if await asyncio.wait_for(proc.wait(), 15) != 0:
                    raise ProviderError("无法创建 BetterColab 的独立 SSH 私钥。")
            except TimeoutError:
                raise ProviderError("创建 BetterColab 独立 SSH 私钥超时。") from None
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
        if os.name != "nt":
            path.chmod(0o600)
        pub = path.with_suffix(".pub")
        key = pub.read_text(encoding="ascii").strip().split()
        if len(key) < 2 or key[0] != "ssh-ed25519" or not re.fullmatch(r"[A-Za-z0-9+/=]{30,220}", key[1]):
            raise ProviderError("BetterColab 的 SSH 公钥格式无效。")
        return path, " ".join(key[:2])

    async def _relay(self, rt: Runtime, public_key: str, mode: str = "proxy", *, trace=None) -> ssh_transport.Relay:
        generation = self._generation
        return await ssh_transport.Relay.start(runtime=rt, public_key=public_key, mode=mode, agent=_AGENT,
                                              factory=ws_connect, proxy_setting=self._proxy_setting,
                                              live=lambda: generation == self._generation,
                                              tasks=self._relay_tasks, trace=trace)

    @staticmethod
    def _server_port(server: ssh_transport.Relay) -> int:
        return server.sockets[0].getsockname()[1]

    async def _known_hosts(self, rt: Runtime, public_key: str) -> tuple[str, Path]:
        async with self._identity_lock:
            alias = ("bettercolab-" + _safe_id(rt.endpoint)).lower()
            if self._known_identity is not None:
                if self._known_identity[0].lower() != alias:
                    raise ProviderError("实例与已固定的主机密钥不一致，已停止连接。")
                return self._known_identity
            generation = self._generation
            relay = await self._relay(rt, public_key)
            probe = self._pin_directory() / f".probe-{alias}-{secrets.token_hex(8)}.known_hosts"
            try:
                key_algo, key_b64, host_key_algos, summary = await ssh_transport.pin_host_key(
                    relay, alias=alias, probe_path=probe
                )
            except ProviderError:
                self._record_limit(relay.trace)
                raise
            if generation != self._generation:
                raise ProviderError("实例已断开，未保存主机密钥。")
            path = self._pin_directory() / f"{alias}-{secrets.token_hex(8)}.known_hosts"
            try:
                with path.open("x", encoding="ascii") as f:
                    f.write(f"{alias} {key_algo} {key_b64}\n")
            except OSError:
                raise ProviderError("本机无法保存 SSH 主机记录，请检查目录权限。[pin=save-failed]") from None
            if os.name != "nt":
                path.chmod(0o600)
            self._known_identity = alias, path
            self._known_host_key_algos = host_key_algos
            await self._progress(f"已通过 Google SSH 通道固定本次实例的主机密钥（{key_algo}）。[{summary}]")
            if generation != self._generation:
                raise ProviderError("实例已断开，未启动 SSH 连接。")
            return alias, path

    async def _ssh(self, rt: Runtime, options: list[str], command: str | None = None) -> tuple[asyncio.subprocess.Process, ssh_transport.Relay]:
        await self._ensure_runtime_token(rt)
        async with self._key_lock:
            private_key, public_key = await self._key()
        alias, known = await self._known_hosts(rt, public_key)
        relay = await self._relay(rt, public_key, "cmd" if command is not None else "proxy")
        quoted_known = ssh_transport._quote_ssh_option_path(known)
        args = [
            runtime_tools.required("ssh"), "-F", "none", "-T", "-i", str(private_key), "-p", str(self._server_port(relay)),
            "-o", "StrictHostKeyChecking=yes", "-o", "CheckHostIP=no",
            "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", f"KexAlgorithms={ssh_transport.SAFE_KEX_ALGORITHMS}",
            "-o", f"ConnectTimeout={ssh_transport.SSH_CONNECT_TIMEOUT}", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
            "-o", f"HostKeyAlgorithms={self._known_host_key_algos}", "-o", f"HostKeyAlias={alias}",
            "-o", f'UserKnownHostsFile="{quoted_known}"',
            "-o", "GlobalKnownHostsFile=none",
            *options, "root@127.0.0.1",
        ]
        if command is not None:
            args.append(command)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                **({"creationflags": 0x08000000} if os.name == "nt" else {}),
            )
        except asyncio.CancelledError:
            relay.close()
            await relay.wait_closed()
            raise
        except (OSError, ValueError):
            relay.close()
            await relay.wait_closed()
            raise ProviderError("无法启动操作系统 OpenSSH 进程。") from None
        self._ssh_processes.add(proc)
        return proc, relay

    async def _stop_ssh(self, process: asyncio.subprocess.Process, relay: ssh_transport.Relay | None) -> None:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 4)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if relay is not None:
            relay.close()
            await relay.wait_closed()
        self._ssh_processes.discard(process)

    async def _close_forward(self) -> None:
        proc, relay = self._tunnel, self._tunnel_relay
        self._tunnel = self._tunnel_relay = self._tunnel_pair = self._forward_generation = None
        if proc is not None:
            await self._stop_ssh(proc, relay)

    async def reset_forward(self) -> None:
        """强制关闭当前本地端口转发，便于上层重连时重建 SSH 隧道。"""
        async with self._forward_lock:
            await self._close_forward()

    def _record_limit(self, trace):
        if trace.http == 429:
            self._forward_after_ns = time.monotonic_ns() + (trace.retry_after or 60) * 1_000_000_000
            self.check_forward_limit()

    def check_forward_limit(self):
        remaining = self._forward_after_ns - time.monotonic_ns()
        if remaining > 0:
            raise ssh_transport.ForwardRateLimited((remaining + 999_999_999) // 1_000_000_000)

    def forward_alive(self, remote_port: int) -> bool:
        return bool(self._runtime is not None and self._forward_generation == self._generation
                    and self._tunnel_pair and self._tunnel_pair[0] == remote_port
                    and self._tunnel is not None and self._tunnel.returncode is None
                    and self._tunnel_relay is not None and self._tunnel_relay.trace.ws == "open")

    async def forward(self, remote_port: int) -> int:
        return await self._forward(_argument_port(remote_port))

    async def _forward(self, remote_port: int) -> int:
        async with self._forward_lock:
            current = self._current()
            generation = self._generation
            if self._releasing is not None and not self._releasing.done():
                raise ProviderError("原实例正在释放，停止转发。")
            if self.forward_alive(remote_port):
                return self._tunnel_pair[1]
            await self._close_forward()
            self.check_forward_limit()
            local = self._local_port()
            forward = f"127.0.0.1:{local}:127.0.0.1:{remote_port}"
            proc, relay = await self._ssh(current, [
                "-o", "ExitOnForwardFailure=yes", "-N", "-L", forward,
            ])
            try:
                deadline = asyncio.get_running_loop().time() + ssh_transport.FORWARD_READY_TIMEOUT
                while asyncio.get_running_loop().time() < deadline:
                    if proc.returncode is not None:
                        break
                    try:
                        _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", local), 0.4)
                        w.close()
                        await w.wait_closed()
                        if generation != self._generation or current is not self._runtime:
                            raise ProviderError("原实例已断开，停止转发。")
                        if proc.returncode is not None or relay.trace.ws != "open":
                            break
                        self._forward_generation = generation
                        self._tunnel, self._tunnel_relay, self._tunnel_pair = proc, relay, (remote_port, local)
                        return local
                    except (OSError, TimeoutError):
                        await asyncio.sleep(0.2)
                self._record_limit(relay.trace)
                reason = "超时" if proc.returncode is None else f"退出码 {proc.returncode}"
                raise ProviderError(f"OpenSSH 严格主机校验或回环转发未完成（{reason}）。"
                                    f"{relay.trace.hint()} [{relay.trace.summary()}]")
            except (Exception, asyncio.CancelledError):
                await asyncio.shield(self._stop_ssh(proc, relay))
                raise

    async def _probe_forward_once(self) -> None:
        # Probe the same loopback destination used by ComfyUI and the native
        # worker. Only the short-lived echo socket goes away after a valid ping.
        marker = secrets.token_hex(24)
        generation = self._generation
        port = await self.forward(8188)
        validated = False
        try:
            response = await self._execute(_probe_script(marker), slot="mount", timeout=60.0)
            if "BC_PORT_BUSY" in response.splitlines():
                raise ProviderError("[PORT] 远端 8188 已被占用，无法验证回环，未终止其他进程。")
            if "BC_PROBE_READY" not in response.splitlines():
                raise ProviderError("未确认 SSH 回环探测器就绪。")
            r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 4)
            try:
                w.write(b"ping")
                await w.drain()
                got = await asyncio.wait_for(r.readexactly(len(marker)), 8)
                if not secrets.compare_digest(got, marker.encode()):
                    raise ProviderError("SSH 转发目标未通过真实性探测。")
            finally:
                w.close()
                await w.wait_closed()
            if generation != self._generation or not self.forward_alive(8188):
                raise ProviderError("验证中的 SSH 连接已断开。")
            await self._progress("OpenSSH 严格主机密钥校验和实例回环 ping 均已通过。保留隧道供引擎复用。")
            validated = True
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            raise ProviderError("Google 的 SSH 运行时未能通过回环端口转发的端到端验证。") from None
        finally:
            if not validated:
                async with self._forward_lock:
                    if self._forward_generation == generation and self._tunnel_pair == (8188, port):
                        await self._close_forward()

    async def _probe_forward(self) -> None:
        # Drive 挂载完成后仅对明确的瞬时网络/超时故障在当前实例原地重试一次，
        # 避免误拆已抢到且刚挂载完 Drive 的显卡实例；任何安全、权限、解析、协商或限流错误立刻中止。
        for attempt in range(2):
            try:
                await self._probe_forward_once()
                return
            except ProviderError as exc:
                if isinstance(exc, ssh_transport.ForwardRateLimited):
                    raise
                msg = str(exc)
                non_retryable = (
                    "主机密钥不一致" in msg
                    or "主机身份密钥发生冲突" in msg
                    or "收到多把不同的主机密钥" in msg
                    or "未通过 Google SSH 通道确认主机密钥" in msg
                    or "真实性探测" in msg
                    or "已断开" in msg
                    or "已切换" in msg
                    or "[PORT]" in msg
                    or bool(re.search(
                        r"(?i)pin=(host-key-conflict|multiple-keys|unconfirmed-relay|"
                        r"probe-unwritable|probe-write-failed|probe-unreadable|"
                        r"parse-failed|negotiation-failed|config-error|launch-error|rate-limited)\b"
                        r"|http[= ](400|401|403|404|429)\b"
                        r"|permission denied|identification|fingerprint|host key verification failed",
                        msg,
                    ))
                )
                transient = (
                    "未能通过回环端口转发的端到端验证" in msg
                    or "未确认 SSH 回环探测器就绪" in msg
                    or "转发未完成（超时）" in msg
                    or "主机密钥确认超时" in msg
                    or bool(re.search(
                        r"(?i)pin=(network-error|timeout)\b"
                        r"|ws=(timeout|closed|network|peer-eof)\b"
                        r"|http[= ](502|503|504)\b",
                        msg,
                    ))
                )
                if attempt == 1 or non_retryable or not transient:
                    raise
                self._kernel_ids.pop("mount", None)
                await self._progress(
                    f"SSH 回环验证遇到瞬时网络波动，正在当前已挂载实例上等待后原地重试一次…（首次诊断：{msg}）"
                )
                await asyncio.sleep(6.0)

    async def stream_weight(self, remote_path: str, sink, offset: int, expected: int) -> None:
        """Stream a verified Drive file into a caller-owned private handle, with a hard byte limit."""
        path = PurePosixPath(remote_path)
        if (not path.is_relative_to("/content/drive/MyDrive") or ".." in path.parts
                or any(ord(c) < 32 for c in remote_path) or not 0 <= offset <= expected):
            raise ProviderError("无效的权重回传路径或字节范围。")
        command = f"tail -c +{offset + 1} -- " + shlex.quote(str(path))
        proc, relay = await self._ssh(self._current(), [], command)
        try:
            async with asyncio.timeout(24 * 3600):
                if proc.stdout is None:
                    raise ProviderError("SSH 未提供权重读取流。")
                count = offset
                while data := await proc.stdout.read(128 * 1024):
                    if count + len(data) > expected:
                        raise ProviderError("权重超出清单大小，已停止本地回传。")
                    sink.write(data)
                    count += len(data)
                if await proc.wait() or count != expected:
                    raise ProviderError("本地回传未完成，已保留临时权重供续传。")
        finally:
            await asyncio.shield(self._stop_ssh(proc, relay))

    async def fetch(self, remote_path: str, local_path: Path, *, timeout: float = 300.0) -> None:
        path = PurePosixPath(remote_path)
        if not path.is_absolute() or ".." in path.parts or "\0" in remote_path or "\n" in remote_path:
            raise ProviderError("成品路径必须是有效的远端绝对路径。")
        target = Path(local_path)
        temporary = target.with_name(target.name + "." + secrets.token_hex(8) + ".part")
        target.parent.mkdir(parents=True, exist_ok=True)
        proc, relay = await self._ssh(self._current(), [], "cat -- " + shlex.quote(str(path)))
        try:
            async with asyncio.timeout(timeout):
                assert proc.stdout is not None
                with temporary.open("xb") as f:
                    while data := await proc.stdout.read(128 * 1024):
                        f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                if await proc.wait() or temporary.stat().st_size == 0:
                    raise ProviderError("SSH 拉取成品失败；检查运行时及 SSH 连接额度。")
                # Never overwrite a finished local file.
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    raise ProviderError("本地同名成品已存在；未覆盖。") from None
                except OSError:
                    # FAT or another filesystem without hard links. Reserve
                    # the exact target exclusively; clean up only this file.
                    with target.open("xb") as dest:
                        try:
                            with temporary.open("rb") as source:
                                shutil.copyfileobj(source, dest)
                            dest.flush()
                            os.fsync(dest.fileno())
                        except BaseException:
                            dest.close()
                            target.unlink(missing_ok=True)
                            raise
        except TimeoutError:
            raise ProviderError("通过 SSH 拉取成品超时。") from None
        finally:
            temporary.unlink(missing_ok=True)
            await asyncio.shield(self._stop_ssh(proc, relay))

    async def disconnect(self) -> None:
        # Coalesce the connect handler's cleanup and RuntimeManager's final
        # sweep. Slow Google reconciliation can continue after the cancel API
        # reports "unconfirmed"; never claim a release or admit a new connect
        # until this exact assignment has actually been reconciled.
        if self._releasing is None or self._releasing.done():
            self._releasing = asyncio.create_task(self._disconnect_owned())
            self._releasing.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        task = self._releasing
        if self._cancel_cleanup:
            done, _ = await asyncio.wait({task}, timeout=_CANCEL_RELEASE_WAIT)
            if not done:
                raise ProviderError("正在后台向 Google 核对本次申请，尚未确认释放；请稍后重试断开。")
        await asyncio.shield(task)

    async def _disconnect_owned(self) -> None:
        self._generation += 1
        self.auth.drive_mounted = False
        async with self._forward_lock:
            await self._close_forward()
        bridges = tuple(self._relay_tasks)
        for t in bridges:
            t.cancel()
        if bridges:
            await asyncio.gather(*bridges, return_exceptions=True)
        for proc in tuple(self._ssh_processes):
            await self._stop_ssh(proc, None)
        self._kernel_ids.clear()
        if self._known_identity is not None:
            # 本地清理失败不得中断后续云端释放。
            with suppress(OSError):
                self._known_identity[1].unlink(missing_ok=True)
            self._known_identity = None
            self._known_host_key_algos = "ssh-ed25519"
        if self._pin_temp is not None:
            with suppress(OSError):
                self._pin_temp.cleanup()
            self._pin_temp = None
        if self._pending_request is not None:
            # GET is non-allocating. An account-wide listing or a guessed
            # endpoint cannot prove ownership and must never trigger unassign.
            params = self._pending_request
            info = await self._google("GET", "/tun/m/assign", params=params, timeout=_CONTROL_TIMEOUT)
            if not isinstance(info, dict) or info.get("nbh", params["nbh"]) != params["nbh"]:
                raise ProviderError("Google 未能核对本次申请；请在 Colab 管理会话中核查。")
            if not self._remember_endpoint(info):
                if not isinstance(info.get("token"), str) or not info["token"]:
                    raise ProviderError("申请状态不明；请重试断开并核对 Colab 管理会话。")
                if self._draining_posts:
                    raise ProviderError("上次分配请求仍在结束中，尚不能确认是否计费；请数秒后重试断开并核对 Colab 管理会话。")
                if self._uncertain_until is not None and time.monotonic() < self._uncertain_until:
                    remain = max(1, math.ceil(self._uncertain_until - time.monotonic()))
                    raise ProviderError(
                        f"分配回包尚未确认，为防漏关计费请约 {remain} 秒后重试断开（也可在 colab.research.google.com 管理会话核对）。"
                    )
                self._pending_request = None
                self._uncertain_until = None
        endpoint = self._owned_endpoint or (self._runtime.endpoint if self._runtime else None)
        if endpoint:
            await self._release_endpoint(endpoint)
            self._release_at = time.monotonic()
            self._owned_endpoint = None
            self._runtime = None
        self._cancel_cleanup = False
        self._forward_after_ns = 0

    async def close(self) -> None:
        # Never close the transport out from under a known release request.
        if self._releasing is not None and not self._releasing.done():
            with suppress(Exception):
                await asyncio.shield(self._releasing)
        if self._owns_http:
            await self._http.aclose()
        await self.auth.close()
