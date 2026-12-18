"""Drive consent for one Colab kernel request. Never transmit local OAuth data to the VM."""
from __future__ import annotations

import asyncio
from uuid import uuid4
from collections.abc import Awaitable, Callable

import httpx

from .auth import ProviderError
from .colab_diagnostics import checked_error, google_json


_GUIDANCE = "请使用与 BetterColab 相同的 Google 账号，并在权限页勾选 Google Drive 复选框后点「继续」。"
_CONSENT_TIMEOUT = 150.0
# Compatibility only for clients without an interactive confirmation UI.
_RETRY_DELAYS = (15,) * 9
_CHALLENGE = "unauthorized_redirect_uri"


class DriveConfirmation:
    """Local equivalent of CLI Enter. No Google data ever crosses this boundary."""

    def __init__(self) -> None:
        self.pending_id: str | None = None
        self._ready = asyncio.Event()

    async def wait(self) -> None:
        self._ready.clear()
        self.pending_id = uuid4().hex
        try:
            await self._ready.wait()
        finally:
            self.pending_id = None

    def confirm(self, prompt_id: str) -> bool:
        if self.pending_id != prompt_id:
            return False
        self.pending_id = None
        self._ready.set()
        return True


def _reply(response: httpx.Response, stage: str) -> dict:
    status = response.status_code
    try:
        data = google_json(response) if response.content.strip() else {}
    except ProviderError:
        data = None
    challenge = isinstance(data, dict) and bool(data.get(_CHALLENGE))
    if isinstance(data, dict) and not data.get("error"):
        # A reason/status can carry a denial even on HTTP 200.
        for key in ("reason", "status"):
            if data.get(key) not in (None, "", "OK", "SUCCESS", 200):
                data = {**data, "error": {"reason": data[key]}}
                break
    error = checked_error(data, status, check_outcome=True)
    if error:
        detail = "含 unauthorized_redirect_uri。" if challenge else ""
        raise ProviderError(f"Google Drive {stage} 失败。{error} {detail}{_GUIDANCE}",
                            status_code=error.status_code)
    if status != 200 or not isinstance(data, dict):
        raise ProviderError(f"Google Drive {stage} 响应无效（HTTP {status}）。{_GUIDANCE}")
    return data


async def authorize_drive(
    endpoint: str,
    request: Callable[..., Awaitable[httpx.Response]],
    open_consent: Callable[[str], Awaitable[None]],
    progress: Callable[[str], Awaitable[None]],
    confirmation: DriveConfirmation | None = None,
) -> None:
    """Negotiate ephemeral access. Only the kernel's mount probe can mark Drive ready."""
    path = f"/tun/m/credentials-propagation/{endpoint}"
    query = {"authtype": "dfs_ephemeral", "version": "2", "propagate": "true", "record": "false"}
    stage = "GET dryrun=true"

    async def exchange(method: str, dryrun: str, **kwargs) -> dict:
        nonlocal stage
        stage = f"{method} dryrun={dryrun}"
        try:
            response = await request(method, path, params={**query, "dryrun": dryrun}, **kwargs)
        except ProviderError as exc:
            raise ProviderError(f"Google Drive {stage} 失败。{exc}", status_code=exc.status_code) from None
        return _reply(response, stage)

    async def grant() -> str:
        token = (await exchange("GET", "true")).get("token")
        if not isinstance(token, str) or not token or not all("!" <= ch <= "~" for ch in token):
            raise ProviderError("Google Drive GET dryrun=true 缺少有效授权令牌（HTTP 200）。")
        return token

    async def submit(token: str, dryrun: str) -> str | None:
        # CLI v0.8.1 multipart scalar placeholder. No file is created or uploaded.
        data = await exchange("POST", dryrun, headers={"X-Goog-Colab-Token": token},
                              files={"file_id": (None, "empty.ipynb")})
        uri = data.get(_CHALLENGE)
        success = data.get("success")
        if isinstance(uri, str) and uri and (success is None or success is False):
            return uri
        # CLI v0.8.1 treats HTTP 200 as a propagation ACK. Extra metadata
        # and an empty redirect field are legal. The kernel must still mount
        # Drive and verify MyDrive before we can report a successful mount.
        if uri is None or uri == "":
            if success is True or (dryrun == "false" and success is None):
                return None
        raise ProviderError(f"Google Drive {stage} 未确认授权（HTTP 200）。{_GUIDANCE}")

    try:
        async with asyncio.timeout(_CONSENT_TIMEOUT):
            token = await grant()
            uri = await submit(token, "true")
            if uri is None:
                uri = await submit(token, "false")
                if uri is None:
                    return
            await progress(f"Google Drive {stage} 需要授权（HTTP 200，含 unauthorized_redirect_uri）。")
            stage = "浏览器授权"
            await open_consent(uri)
            await progress("已打开浏览器进行 Google Drive 授权：" + _GUIDANCE)
            if confirmation is not None:
                # Consume the grant exactly once after the user's explicit action.
                stage = "等待你在 BetterColab 中点击「我已授权，继续」"
                await progress(stage + "。")
                await confirmation.wait()
                await progress("正在向 Google 确认 Drive 权限。")
                if await submit(token, "false") is None:
                    return
                raise ProviderError("Google Drive POST dryrun=false 仍要求授权"
                                    "（HTTP 200，含 unauthorized_redirect_uri）。" + _GUIDANCE)

            for attempt, delay in enumerate(_RETRY_DELAYS):
                await asyncio.sleep(delay)
                if attempt:
                    token = await grant()
                if await submit(token, "false") is None:
                    return
                stage = "POST dryrun=false 仍要求授权（HTTP 200，含 unauthorized_redirect_uri）"
                if attempt == 0:
                    await progress("仍在等待 Google Drive 授权。" + _GUIDANCE)
    except TimeoutError:
        pass
    raise ProviderError(f"Google Drive 授权等待超时。{stage}。{_GUIDANCE}")
