"""Desktop auth using the official Google Cloud CLI. No global ADC reads or writes.

gcloud handles Google's real consent flow. Its temporary, app-created SDK directory
is removed after use. Only BetterColab's OS credential-store entry retains the
authorized_user record. No third-party OAuth client constants or copied tokens.
"""
import asyncio
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile

SCOPES = ("openid", "https://www.googleapis.com/auth/cloud-platform",
          "https://www.googleapis.com/auth/userinfo.email", "https://www.googleapis.com/auth/colaboratory")


class AdcError(RuntimeError):
    pass


def executable():
    # Never search the working directory for an arbitrary gcloud executable.
    cwd = Path.cwd().resolve()
    paths = [p for p in os.get_exec_path() if os.path.isabs(p) and Path(p).resolve() != cwd]
    path = shutil.which("gcloud", path=os.pathsep.join(paths))
    if path and Path(path).is_absolute() and Path(path).resolve().parent != cwd:
        return path
    if os.name == "nt":
        # Windows 刚安装完 Google Cloud SDK 且尚未重启进程时，自动扫描官方默认安装目录
        for env_key in ("LOCALAPPDATA", "ProgramFiles(x86)", "ProgramFiles"):
            root = os.environ.get(env_key)
            if not root or not os.path.isabs(root):
                continue
            candidate = Path(root) / "Google" / "Cloud SDK" / "google-cloud-sdk" / "bin" / "gcloud.cmd"
            try:
                if candidate.is_file() and not candidate.is_symlink() and candidate.resolve().parent != cwd:
                    return str(candidate)
            except OSError:
                continue
    return None


def _env(directory, proxy):
    env = {key:value for key,value in os.environ.items()
           if not key.upper().startswith(("CLOUDSDK_", "GOOGLE_"))}
    env.update(CLOUDSDK_CONFIG=str(directory), CLOUDSDK_CORE_DISABLE_USAGE_REPORTING="true",
               CLOUDSDK_CORE_DISABLE_FILE_LOGGING="true", CLOUDSDK_CORE_DISABLE_PROMPTS="true")
    if proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = proxy
    bypass = env.get("NO_PROXY", env.get("no_proxy", ""))
    env["NO_PROXY"] = env["no_proxy"] = ",".join(filter(None,[bypass, "127.0.0.1", "localhost", "::1"]))
    return env


async def _invoke(args, directory, proxy, *, capture=False, timeout=240):
    exe = executable()
    if not exe:
        raise AdcError("未检测到 Google Cloud CLI。请安装官方 gcloud 并重启应用，或使用高级自有 OAuth 客户端。")
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
               else {"start_new_session": True})
    proc = await asyncio.create_subprocess_exec(exe, "auth", "application-default", *args, "--quiet",
                "--verbosity=error", env=_env(directory, proxy), cwd=str(directory),
                stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL, **options)
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout)
        if proc.returncode:
            raise AdcError("gcloud 未完成授权：请检查浏览器同意、网络代理、账号权限和 Google Cloud CLI 版本。")
        return stdout
    except TimeoutError:
        raise AdcError("等待 Google 授权超时，请重试。") from None
    finally:
        if proc.returncode is None:
            try:
                if os.name == "nt":
                    # gcloud.cmd is a wrapper. Cancelling only its parent leaves the callback listener alive.
                    taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
                    stop = await asyncio.create_subprocess_exec(str(taskkill), "/PID", str(proc.pid), "/T", "/F",
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    await stop.wait()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()


def _checked(record):
    # Reject external/service-account credentials, custom token endpoints and executable credential sources.
    if not isinstance(record, dict) or record.get("type") != "authorized_user":
        raise AdcError("未取得桌面用户授权凭据。")
    for key in ("client_id", "client_secret", "refresh_token"):
        if not isinstance(record.get(key), str) or not record[key] or len(record[key]) > 8192:
            raise AdcError("gcloud 未返回完整的用户授权。")
    if record.get("token_uri", "https://oauth2.googleapis.com/token") != "https://oauth2.googleapis.com/token":
        raise AdcError("不支持非 Google 令牌服务。")
    return {k:record[k] for k in ("type", "client_id", "client_secret", "refresh_token")}


async def _print(directory, proxy):
    result = await _invoke(["print-access-token"], directory, proxy, capture=True, timeout=45)
    token = (result or b"").strip()
    if not token or len(token)>16384 or any(c <= 32 or c >= 127 for c in token):
        raise AdcError("gcloud 未取得有效访问令牌。")
    return token.decode("ascii")


async def authorize(proxy):
    with tempfile.TemporaryDirectory(prefix="bettercolab-auth-") as directory:
        await _invoke(["login", "--launch-browser", "--disable-quota-project", "--scopes="+",".join(SCOPES)],
                      directory, proxy)
        path = Path(directory)/"application_default_credentials.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            raise AdcError("gcloud 未在隔离配置中保存凭据。不会回退读取你的其他 Google 账号。")
        try:
            record = _checked(json.loads(path.read_bytes()))
        except (ValueError, OSError):
            raise AdcError("无法读取本次 gcloud 登录产生的凭据。") from None
        return record, await _print(directory, proxy)


async def refresh(record, proxy):
    with tempfile.TemporaryDirectory(prefix="bettercolab-refresh-") as directory:
        path = Path(directory)/"application_default_credentials.json"
        with os.fdopen(os.open(path,os.O_WRONLY | os.O_CREAT | os.O_EXCL,0o600),"w") as fp:
            json.dump(_checked(record),fp)
        return await _print(directory, proxy)
