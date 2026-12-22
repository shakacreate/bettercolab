"""Read-only instance discovery and explicit, authenticated runs on existing machines."""
import asyncio
import json
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field, SecretStr

from .cloud_catalog import CLOUD_MODELS, CUDA_RUNTIME
from .models import WireModel
from .network import proxy_url
from .runtime_tools import required
from .service import MaintenanceConflict

ENDPOINTS = {"runpod": "https://rest.runpod.io/v1/pods",
             "vast": "https://console.vast.ai/api/v1/instances"}
ERRORS = {
    "DRIVE": "Drive 未挂载，请检查当前实例。",
    "PATH": "缓存目录权限或路径异常，已停止。",
    "MISSING": "存储中没有完整权重，请先选择下载并保存。",
    "CORRUPT": "文件已存在但未通过校验，请检查远端缓存或权重。未覆盖。",
    "SPACE": "云机或云盘空间不足，需额外预留 3 GiB。",
    "HASH": "大小或 SHA-256 不符，已阻止加载。",
    "RCLONE": "云机缺少 rclone，请先在远端配置云盘。",
    "STORAGE": "rclone 传输失败，请核对远端别名、权限及同名文件。",
    "HOST": "仅支持 Linux x86-64 云机。",
    "BUSY": "云机已有语言模型任务。",
    "ENGINE": "推理失败，请检查显存、CUDA 驱动、Linux 运行库及输入长度。",
    "BINARY": "无法准备锁定的 llama.cpp 运行时。",
    "TIMEOUT": "远端操作超时，未自动重试。",
}


class Discovery(WireModel):
    provider: Literal["runpod", "vast"]
    apiKey: SecretStr = Field(min_length=1, max_length=512)


class Run(WireModel):
    target: str = Field(pattern=r"^(colab|[a-f0-9]{32})$", default="colab")
    modelId: str = Field(min_length=1, max_length=80)
    remote: str = Field(default="", max_length=140, pattern=r"^([A-Za-z][A-Za-z0-9_-]{0,62}(:[A-Za-z0-9][A-Za-z0-9_.-]{0,62})?)?$")
    seed: bool = False
    fast: bool = False
    prompt: str = Field(default="", max_length=1600, repr=False)


def instances(provider, data):
    rows = data if isinstance(data, list) else data["pods" if provider == "runpod" else "instances"]
    for row in rows[:100]:
        if provider == "runpod":
            direct = (row.get("ssh") or {}).get("direct") or {}
            host, port, user = direct.get("host"), direct.get("port"), direct.get("username") or "root"
            if not direct:
                host = row.get("publicIp")
                port = (row.get("portMappings") or {}).get("22")
            gpu = (row.get("gpu") or {}).get("id") or (row.get("machine") or {}).get("gpuDisplayName")
            status = row.get("desiredStatus") or row.get("status")
        else:
            host, port, user = row.get("ssh_host"), row.get("ssh_port"), "root"
            gpu, status = row.get("gpu_name"), row.get("actual_status")
        addr = None
        if (str(status).lower() == "running" and isinstance(host, str)
                and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,251}", host)
                and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,63}", user)
                and str(port).isdigit() and 0 < int(port) <= 65535):
            addr = (user, host, int(port))
        yield {"id": str(row["id"])[:80], "gpu": str(gpu or "GPU")[:80],
               "status": str(status)[:40], "ssh": f"{user}@{host}:{port}" if addr else ""}, addr


async def ssh_run(addr, code):
    user, host, port = addr
    args = [required("ssh"), "-F", "none", "-T", "-o", "BatchMode=yes", "-o",
            "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no",
            "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30", "-p", str(port),
            f"{user}@{host}", "python3 -I -"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(code.encode()), 7200)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    except (TimeoutError, OSError):
        raise RuntimeError("SSH 不可用或超时。请在云平台确认原任务状态。") from None
    if proc.returncode:
        raise RuntimeError("SSH 执行失败，请先验证 known_hosts、密钥登录和远端 Python 3。")
    return stdout.decode("utf-8", "replace")


class Cloud:
    def __init__(self, service):
        self.service = service
        self.targets = {}
        self.lock = asyncio.Lock()

    async def discover(self, request):
        key = request.apiKey.get_secret_value()
        if not re.fullmatch(r"[\x21-\x7e]+", key):
            raise ValueError("平台密钥格式无效。")
        try:
            proxy = proxy_url(self.service.config.get().networkProxyUrl) or None
            async with httpx.AsyncClient(timeout=20, trust_env=False, proxy=proxy, follow_redirects=False) as client:
                response = await client.get(ENDPOINTS[request.provider], headers={"Authorization": "Bearer " + key})
                response.raise_for_status()
                rows = list(instances(request.provider, response.json()))
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"平台拒绝请求（HTTP {exc.response.status_code}），请检查权限。") from None
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
            raise RuntimeError("无法读取该平台的实例列表。") from None
        self.targets.clear()
        result = []
        for info, addr in rows:
            handle = secrets.token_hex(16) if addr else ""
            if addr:
                self.targets[handle] = (time.monotonic() + 900, addr)
            result.append(dict(info, target=handle))
        return {"instances": result}

    async def run(self, request, *, panel=""):
        if request.fast and (request.seed or request.remote):
            raise ValueError("SSD 直拉与云盘保存不能同时选择。")
        if request.modelId not in CLOUD_MODELS or not (request.prompt.strip() or request.seed or panel):
            raise ValueError("请选择已锁定模型并填写问题，或先保存权重。")
        if self.lock.locked():
            raise MaintenanceConflict("已有云端语言模型操作。")
        async with self.lock:
            colab = request.target == "colab"
            s = self.service
            remote = request.remote
            if remote and ":" not in remote:
                remote += ":"
            job = dict(spec=CLOUD_MODELS[request.modelId], archives=CUDA_RUNTIME,
                       remote=remote, seed=request.seed, fast=request.fast, panel=panel, prompt=request.prompt.strip(), colab=colab,
                       root=s.config.get().driveModelsRoot if colab else "")
            code = Path(__file__).with_name("cloud_worker.py").read_text("utf-8") + f"\nentry({job!r})\n"
            if colab:
                wrapper = ("import subprocess as _bc_sub\n"
                           f"print(_bc_sub.run(['python3','-I','-'],input={code.encode()!r},"
                           "stdout=_bc_sub.PIPE,stderr=_bc_sub.DEVNULL,timeout=7100).stdout.decode())")
                output = await s.cloud_run(wrapper) if not panel else await s.runtime.provider.run(wrapper,timeout=7200)
            else:
                expiry, addr = self.targets.get(request.target, (0, None))
                if addr is None or expiry < time.monotonic():
                    raise ValueError("请重新读取已有实例。")
                output = await ssh_run(addr, code)
            try:
                raw = next(line[9:] for line in output.splitlines() if line.startswith("BC_CLOUD "))
                result = json.loads(raw)
                if "error" in result:
                    raise RuntimeError(ERRORS.get(result["error"], "云机读写失败，请检查磁盘、网络和运行时。"))
                if not isinstance(result["text"], str) or type(result["cacheHit"]) is not bool:
                    raise ValueError
                return {"text": result["text"][:16000], "cacheHit": result["cacheHit"]}
            except (StopIteration, TypeError, ValueError, KeyError):
                raise RuntimeError("云机未返回有效结果，请核对任务状态。") from None
