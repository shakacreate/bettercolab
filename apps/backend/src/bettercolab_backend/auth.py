"""Google installed-app OAuth2 PKCE, using system browser and OS credential store."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

import httpx

from . import adc
from .network import ExternalHttp, proxy_url


class ProviderError(RuntimeError):
    """Sanitized, user-facing error raised at the Google provider boundary."""

    def __init__(self, message: str = "", *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


_GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
_USER_INFO = "https://openidconnect.googleapis.com/v1/userinfo"
# Mirror the official CLI v0.8.1 OAuth scopes. Drive uses Google's separate
# runtime consent and ephemeral credential propagation; never copy OAuth tokens into the VM.
SCOPES = (
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
)
_KEYRING_NAME = "org.bettercolab.desktop"
_KEYRING_KEY = "google-oauth"
_CONNECT_TIMEOUT = 30.0


def _mask_email(email: str) -> str:
    # Only expose the first character and an ordinary domain, even for
    # malformed account metadata recovered from a legacy keyring entry.
    parts = re.fullmatch(r"([^@\s]+)@([A-Za-z0-9.-]+)", email)
    return f"{parts[1][0]}***@{parts[2]}" if parts else ""


class CredentialStore:
    """Treat a missing/locked desktop keyring as unavailable, not a plaintext fallback."""
    def get(self) -> str | None:
        import keyring
        return keyring.get_password(_KEYRING_NAME, _KEYRING_KEY)

    def set(self, value: str) -> None:
        import keyring
        keyring.set_password(_KEYRING_NAME, _KEYRING_KEY, value)

    def clear(self) -> None:
        import keyring
        from keyring.errors import PasswordDeleteError
        try:
            keyring.delete_password(_KEYRING_NAME, _KEYRING_KEY)
        except PasswordDeleteError:
            if self.get() is not None:
                raise


class AuthManager:
    def __init__(
        self, state_dir: Path, *, store: Any = None,
        browser: Any = webbrowser.open, client: httpx.AsyncClient | None = None, proxy_setting=lambda: "",
    ) -> None:
        override = os.environ.get("BETTERCOLAB_GOOGLE_OAUTH_CONFIG")
        self.config_file = Path(override).expanduser() if override else Path(state_dir) / "google-oauth-client.json"
        self._store = store if store is not None else CredentialStore()
        self._open_browser = browser
        self._proxy_setting = proxy_setting
        self._http = client if client is not None else ExternalHttp(_CONNECT_TIMEOUT, proxy_setting)
        self._login_task: asyncio.Task | None = None
        self._committing_login = False
        self._owns_http = client is None
        self._tokens: dict[str, Any] | None = None
        self._restored = False
        self._lock = asyncio.Lock()
        self.drive_mounted = False

    def _desktop_config(self) -> dict[str, str]:
        try:
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))["installed"]
            cid = raw["client_id"]
            secret = raw.get("client_secret", "")
            if not isinstance(cid, str) or not re.fullmatch(r"[a-zA-Z0-9._-]+\.apps\.googleusercontent\.com", cid):
                raise ValueError("not a Google installed application")
            if not isinstance(secret, str):
                raise ValueError("invalid secret")
            return {"client_id": cid, "client_secret": secret}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ProviderError(
                "缺少 Google OAuth 桌面客户端配置：请设置 BETTERCOLAB_GOOGLE_OAUTH_CONFIG，"
                "或将已获准使用 Colab scope 的 Google 桌面应用 JSON 放入 BetterColab 设置目录。"
            ) from None

    @property
    def ready(self) -> bool:
        return self._custom_ready() or bool(adc.executable())

    @property
    def login_pending(self) -> bool:
        return self._login_task is not None and not self._login_task.done()

    def _custom_ready(self) -> bool:
        try:
            self._desktop_config()
        except ProviderError:
            return False
        return True

    async def _restore(self) -> None:
        if self._restored:
            return
        # Callers hold _lock, so another restore cannot run alongside this one.
        # A login cancelled during the keyring read must not mark it complete.
        try:
            raw = await asyncio.wait_for(asyncio.to_thread(self._store.get), 5.0)
            tokens = json.loads(raw) if raw else None
            if isinstance(tokens, dict) and tokens.get("method") == "adc":
                self._tokens = {"method": "adc", "adc": adc._checked(tokens.get("adc")),
                                "email": tokens.get("email"), "expires_at": 0, "bound": False}
            elif (isinstance(tokens, dict) and isinstance(tokens.get("access_token"), str)
                    and type(tokens.get("expires_at")) in (int, float)
                    and tokens.get("client_id") == self._desktop_config()["client_id"]):
                self._tokens = {**tokens, "bound": False}
        except Exception:
            self._tokens = None
        self._restored = True

    def _status(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "authenticated": bool(self._tokens and (
                self._tokens.get("bound") is True and (
                    self._tokens.get("refresh_token") or self._tokens.get("adc") or self._tokens.get("expires_at", 0) > time.time()
                )
            )),
            "driveMounted": self.drive_mounted,
            "adcAvailable": bool(adc.executable()), "customClientConfigured": self._custom_ready(),
        }
        if result["authenticated"]:
            result["authMethod"] = self._tokens.get("method", "custom")
        if self._tokens and isinstance(self._tokens.get("email"), str):
            masked = _mask_email(self._tokens["email"])
            if masked:
                result["email"] = masked
        return result

    async def status(self) -> dict[str, Any]:
        # The OAuth browser may stay open for minutes. Status and cancel must not block on it.
        if self.login_pending:
            return self._status()
        async with self._lock:
            await self._restore()
            return self._status()

    async def _persist(self, tokens: dict[str, Any]) -> None:
        if tokens.get("method") != "adc" and not tokens.get("refresh_token"):
            raise ProviderError("Google 未授予可续期登录，请重新同意并确认离线访问权限。")
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._store.set, json.dumps(tokens, separators=(",", ":"))),
                5.0,
            )
        except Exception:
            raise ProviderError("系统凭据库不可用或已锁定；未保存令牌，登录未完成。") from None

    async def _exchange(self, payload: dict[str, str]) -> dict[str, Any]:
        try:
            response = await self._http.post(_GOOGLE_TOKEN, data=payload)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data.get("access_token"), str) or not data["access_token"]:
                raise ValueError("missing access token")
            expires_in = int(data.get("expires_in", 0))
            if not 0 < expires_in <= 86400:
                raise ValueError("invalid expires_in")
            data["expires_at"] = time.time() + expires_in
            return data
        except httpx.HTTPStatusError as exc:
            try:
                revoked = exc.response.json().get("error") == "invalid_grant"
            except (AttributeError, ValueError):
                revoked = False
            if revoked and payload.get("grant_type") == "refresh_token":
                self._tokens = None
                try:
                    await asyncio.wait_for(asyncio.to_thread(self._store.clear), 5)
                except Exception:
                    pass
                raise ProviderError("Google 已撤销或过期了登录授权，请重新登录。") from None
            raise ProviderError("Google 拒绝 OAuth 令牌请求，请核对桌面应用客户端、测试用户名单及 Colab 权限。") from None
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            raise ProviderError("Google OAuth 换取令牌失败，请检查代理和连接后重试。") from None

    async def _identity(self, token: str) -> dict[str, Any]:
        try:
            response = await self._http.get(_USER_INFO, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
            data = response.json()
            if not data.get("sub") or data.get("email_verified") is not True or not isinstance(data.get("email"), str):
                raise ValueError("missing verified account")
            return data
        except (httpx.HTTPError, ValueError, AttributeError):
            raise ProviderError("未能确认 Google 登录账号。请重新授权。") from None

    async def _authorization_code(self, config: dict[str, str]) -> tuple[str, str, str]:
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            status, body = "400 Bad Request", "Invalid OAuth callback."
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
                if len(raw) > 16384:
                    raise ValueError
                method, target, _ = raw.split(b"\r\n", 1)[0].decode("ascii").split()
                parsed = urlsplit(target)
                args = parse_qs(parsed.query, max_num_fields=12)
                callback_state = args.get("state", [""])[0]
                if method != "GET" or parsed.path != "/oauth2callback" or not hmac.compare_digest(callback_state, state):
                    raise ValueError
                if "error" in args and not future.done():
                    future.set_exception(ProviderError("Google 授权未完成。"))
                    body = "Google authorization was not completed."
                else:
                    code = args.get("code", [""])[0]
                    if not code or len(code) > 4096 or future.done():
                        raise ValueError
                    status, body = "200 OK", "Google authorization received. You may close this tab."
                    future.set_result(code)
            except (ValueError, OSError, UnicodeError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                pass
            finally:
                response = body.encode("ascii")
                writer.write(
                    f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                    f"Content-Length: {len(response)}\r\nCache-Control: no-store\r\n"
                    "Referrer-Policy: no-referrer\r\nConnection: close\r\n\r\n".encode("ascii") + response
                )
                try:
                    await writer.drain()
                except (OSError, ConnectionError):
                    pass
                writer.close()

        try:
            server = await asyncio.start_server(receive, "127.0.0.1", 0, limit=16384)
        except OSError:
            raise ProviderError("无法启动本机 Google OAuth 回调端口。") from None
        async with server:
            port = server.sockets[0].getsockname()[1]
            uri = f"http://127.0.0.1:{port}/oauth2callback"
            query = urlencode({
                "client_id": config["client_id"], "response_type": "code", "redirect_uri": uri,
                "scope": " ".join(SCOPES), "state": state, "code_challenge": challenge,
                "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent select_account",
            })
            try:
                opened = await asyncio.to_thread(self._open_browser, f"{_GOOGLE_AUTH}?{query}")
                if not opened:
                    raise ProviderError("无法打开系统浏览器完成 Google 授权。")
                code = await asyncio.wait_for(future, timeout=180.0)
            except TimeoutError:
                raise ProviderError("等待 Google 授权超时。请再次点击登录。") from None
        return code, verifier, uri

    async def _verify_colab(self, token: str):
        # Read-only; NEVER use /assign, create a VM, or request billable work to validate login.
        try:
            resp = await self._http.get("https://colab.research.google.com/tun/m/assignments",
                         params={"authuser":"0"}, headers={"Authorization":f"Bearer {token}",
                                                         "X-Colab-Client-Agent":"colab-cli"})
            resp.raise_for_status()
            text = resp.text.strip()
            if text.startswith(")]}'"):
                text = text.partition("\n")[2]
            if not isinstance(json.loads(text).get("assignments"), list):
                raise ValueError()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {401,403}:
                raise ProviderError("Google 登录成功，但 Colab 拒绝读取实例列表。请检查账号、授权范围及组织政策；未分配 GPU。") from None
            raise ProviderError("Colab 未确认账号绑定，请稍后重试；未分配 GPU。") from None
        except (httpx.HTTPError, ValueError, AttributeError):
            raise ProviderError("无法确认 Colab 实例列表，请检查网络代理；未分配 GPU。") from None

    async def _login(self, requested):
        async with self._lock:
            await self._restore()
            method = requested
            if method == "auto":
                method = ((self._tokens or {}).get("method") or
                          ("custom" if self._tokens else "adc" if adc.executable() else "custom"))
            if method not in {"adc","custom"}:
                raise ProviderError("不支持的授权方式。")
            if self._status()["authenticated"] and self._tokens.get("method","custom") == method:
                return self._status()
            if method == "adc":
                try:
                    proxy = proxy_url(self._proxy_setting())
                    if self._tokens and self._tokens.get("method") == "adc":
                        record = self._tokens["adc"]
                        token = await adc.refresh(record,proxy)
                    else:
                        record, token = await adc.authorize(proxy)
                    identity = await self._identity(token)
                    await self._verify_colab(token)
                    durable = {"method":"adc","adc":record,"email":identity["email"],"bound":True}
                    self._committing_login = True
                    await self._persist(durable)
                    self._tokens = {**durable, "access_token":token,"expires_at":time.time()+300}
                except adc.AdcError as exc:
                    raise ProviderError(str(exc)) from None
                except OSError:
                    raise ProviderError("Google Cloud CLI 未能启动，请检查安装与权限。") from None
                return self._status()
            if (self._tokens and self._tokens.get("method", "custom") == "custom"
                    and self._tokens.get("refresh_token") and self._custom_ready()):
                # Reconfirm the OS-stored account without opening a new consent
                # flow. Do not publish bound=True before all probes and the
                # durable write succeed; a rejected refresh must fail closed.
                refreshed = await self._exchange({
                    **self._bound_client(), "grant_type": "refresh_token",
                    "refresh_token": self._tokens["refresh_token"],
                })
                token = refreshed["access_token"]
                identity = await self._identity(token)
                if self._tokens.get("subject") not in (None, identity["sub"]):
                    raise ProviderError("当前 Google 账号与已保存的凭据不符，请退出后重新绑定。")
                await self._verify_colab(token)
                restored = {**self._tokens, **refreshed, "subject": identity["sub"],
                            "email": identity["email"], "bound": True}
                self._committing_login = True
                await self._persist(restored)
                self._tokens = restored
                return self._status()
            if requested == "auto" and not self._custom_ready():
                raise ProviderError("没有可用的桌面登录方式：安装官方 Google Cloud CLI（gcloud）后可用浏览器直接登录；高级用户可配置自己的 OAuth 客户端。")
            config = self._desktop_config()
            code, verifier, uri = await self._authorization_code(config)
            tokens = await self._exchange({
                **config, "grant_type":"authorization_code","code":code,
                "redirect_uri":uri,"code_verifier":verifier,
            })
            identity = await self._identity(tokens["access_token"])
            await self._verify_colab(tokens["access_token"])
            new_tokens = {**tokens, "email":identity["email"],"subject":identity["sub"],
                          "method":"custom","client_id":config["client_id"], "bound":True}
            self._committing_login = True
            await self._persist(new_tokens)
            self._tokens = new_tokens
            return self._status()

    async def login(self, method="auto") -> dict[str, Any]:
        if self.login_pending:
            raise ProviderError("已有 Google 登录等待完成。")
        task = self._login_task = asyncio.create_task(self._login(method))
        try:
            return await task
        except asyncio.CancelledError:
            raise ProviderError("已取消 Google 登录，未申请 Colab 实例。") from None
        finally:
            if self._login_task is task:
                self._committing_login = False
                self._login_task = None

    async def switch_profile(self, raw):
        # Keep the active account intact through browser cancellation and failed verification.
        if self.login_pending:
            raise ProviderError("已有登录等待完成。")

        class Staging:
            value = raw
            def get(self):
                return self.value
            def set(self, value):
                self.value = value
            def clear(self):
                self.value = None

        async def verify():
            async with self._lock:
                staged = Staging()
                candidate = AuthManager(self.config_file.parent, store=staged, browser=self._open_browser,
                                        client=self._http, proxy_setting=self._proxy_setting)
                candidate.config_file = self.config_file
                await candidate._restore()
                if raw and not candidate._tokens:
                    raise ProviderError("已保存的登录不可用，请重新授权。")
                await candidate.login()
                durable = json.loads(staged.get())
                if raw and durable.get("email") != json.loads(raw).get("email"):
                    raise ProviderError("授权账号不匹配，请重新保存。")
                self._committing_login = True
                await self._persist(durable)
                self._tokens = candidate._tokens
                self._restored = True
                self.drive_mounted = False

        task = self._login_task = asyncio.create_task(verify())
        try:
            await task
        except asyncio.CancelledError:
            raise ProviderError("登录已取消。") from None
        finally:
            self._committing_login = False
            self._login_task = None

    async def cancel(self):
        task = self._login_task
        if task is not None and not task.done():
            if not self._committing_login:
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return await self.status()

    async def access_token(self) -> str:
        async with self._lock:
            await self._restore()
            if self._tokens and not self._tokens.get("bound"):
                # Polling or a direct connect call is not user confirmation to
                # restore a previous login after restarting the desktop app.
                raise ProviderError("重启后请点一次「确认绑定」以恢复当前 Google 会话。")
            return await self._current_token_locked()

    def _bound_client(self):
        client = self._desktop_config()
        if self._tokens.get("client_id") != client["client_id"]:
            raise ProviderError("桌面 OAuth 客户端已更换，请退出后重新绑定 Google 账号。")
        return client

    async def _current_token_locked(self) -> str:
        if not self._tokens:
            raise ProviderError("请先登录 Google。")
        if self._tokens.get("expires_at", 0) > time.time() + 60:
            return self._tokens["access_token"]
        if self._tokens.get("method") == "adc":
            try:
                token = await adc.refresh(self._tokens["adc"], proxy_url(self._proxy_setting()))
                await self._verify_colab(token)
            except (adc.AdcError, OSError):
                raise ProviderError("gcloud 未能刷新授权。请检查代理、安装和账号，必要时退出后重新登录。") from None
            self._tokens.update(access_token=token, expires_at=time.time()+300, bound=True)
            return token
        if not self._tokens.get("refresh_token"):
            raise ProviderError("Google 登录已过期，请重新登录。")
        refreshed = await self._exchange({
            **self._bound_client(), "grant_type": "refresh_token",
            "refresh_token": self._tokens["refresh_token"],
        })
        identity = await self._identity(refreshed["access_token"])
        if identity["sub"] != self._tokens.get("subject"):
            raise ProviderError("刷新后的 Google 账号不匹配，请核对桌面客户端并重新绑定。")
        new_tokens = {**self._tokens, **refreshed}
        await self._verify_colab(new_tokens["access_token"])
        new_tokens["bound"] = True
        await self._persist(new_tokens)
        self._tokens = new_tokens
        return new_tokens["access_token"]

    @staticmethod
    def validate_drive_uri(uri: str) -> None:
        # Google provides this URI in the credentials-propagation response.
        try:
            parsed = urlsplit(uri)
            if (parsed.scheme != "https" or parsed.hostname not in {
                "accounts.google.com", "colab.research.google.com",
                "drive.google.com", "docs.google.com",
            } or parsed.username is not None or parsed.password is not None
                    or parsed.port not in (None, 443) or "\\" in uri
                    or any(ord(ch) < 33 or ord(ch) == 127 for ch in uri)):
                raise ValueError
        except ValueError:
            raise ProviderError("Google 返回了无法验证的 Drive 授权地址。") from None

    async def approve_drive(self, uri: str) -> None:
        self.validate_drive_uri(uri)
        try:
            opened = await asyncio.to_thread(self._open_browser, uri)
        except Exception:
            # OS browser errors can embed the full consent URL.
            opened = False
        if not opened:
            raise ProviderError("无法打开浏览器完成 Google Drive 授权。请检查默认浏览器，重试时选择已绑定账号；如已分配 GPU，请先核对计费状态。")

    async def logout(self) -> None:
        await self.cancel()
        async with self._lock:
            self._tokens = None
            self._restored = True
            self.drive_mounted = False
            try:
                await asyncio.wait_for(asyncio.to_thread(self._store.clear), 5)
            except (ImportError, TimeoutError):
                raise ProviderError("无法确认已从系统凭据库清除 Google 凭据。") from None
            except Exception:
                raise ProviderError("系统凭据库未能清除 Google 凭据。") from None

    async def close(self) -> None:
        if self.login_pending:
            await self.cancel()
        if self._owns_http:
            await self._http.aclose()
