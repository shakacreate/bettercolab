"""Offline CPU completion. Only explicit install requests can access model hosting."""
import asyncio
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import httpx
from pydantic import Field

from .models import WireModel
from .network import proxy_url
from .runtime_tools import required

MODELS = {
    "qwen3-0.6b": {
        "filename": "Qwen3-0.6B-Q8_0.gguf",
        "source": "Qwen/Qwen3-0.6B-GGUF",
        "revision": "23749fefcc72300e3a2ad315e1317431b06b590a",
        "sizeBytes": 639446688,
        "sha256": "9465e63a22add5354d9bb4b99e90117043c7124007664907259bd16d043bb031"
    },
    "qwen3-4b": {
        "filename": "Qwen3-4B-Q4_K_M.gguf",
        "source": "Qwen/Qwen3-4B-GGUF",
        "revision": "bc640142c66e1fdd12af0bd68f40445458f3869b",
        "sizeBytes": 2497280256,
        "sha256": "7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5"
    },
    "qwen3-8b": {
        "filename": "Qwen3-8B-Q4_K_M.gguf",
        "source": "Qwen/Qwen3-8B-GGUF",
        "revision": "7c41481f57cb95916b40956ab2f0b139b296d974",
        "sizeBytes": 5027783488,
        "sha256": "d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785"
    },
    "deepseek-r1-distill-qwen-1.5b": {
        "filename": "DeepSeek-R1-Distill-Qwen-1.5B-Q4_K_M.gguf",
        "source": "bartowski/DeepSeek-R1-Distill-Qwen-1.5B-GGUF",
        "revision": "9cc28b17e86fa2415fcb070f8ee5ec27c965aa61",
        "sizeBytes": 1117320800,
        "sha256": "1741e5b2d062b07acf048bf0d2c514dadf2a48f94e2b4aa0cfe069af3838ee2f"
    }
}


class Selection(WireModel):
    modelId: str = Field(min_length=1, max_length=80)


class Completion(Selection):
    prompt: str = Field(min_length=1, max_length=1200)


class LocalLLM:
    def __init__(self, folder: Path):
        self.folder = folder
        self.busy = asyncio.Lock()
        self.progress = {}

    def catalog(self):
        rows = []
        for key, entry in MODELS.items():
            path = self.folder / entry["filename"]
            rows.append({"id": key, "source": entry["source"], "sizeBytes": entry["sizeBytes"],
                         "filename": path.name, "downloadedBytes": self.progress.get(key, 0),
                         "installed": path.is_file() and not path.is_symlink() and path.stat().st_size == entry["sizeBytes"]})
        return {"models": rows}

    def select(self, key):
        if key not in MODELS:
            raise ValueError("不支持该本地语言模型。")
        if self.busy.locked():
            raise RuntimeError("本地语言模型正在下载或推理，请稍后再试。")
        spec = MODELS[key]
        return spec, self.folder / spec["filename"]

    @staticmethod
    def valid(path, spec):
        if not path.is_file() or path.is_symlink() or path.stat().st_size != spec["sizeBytes"]:
            return False
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest() == spec["sha256"]

    async def install(self, key, proxy):
        spec, path = self.select(key)
        async with self.busy:
            if await asyncio.to_thread(self.valid, path, spec):
                return self.catalog()
            self.folder.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(self.folder).free < spec["sizeBytes"] + 100_000_000:
                raise ValueError("可用磁盘空间不足。")
            url = "https://huggingface.co/{source}/resolve/{revision}/{filename}".format(**spec)
            digest = hashlib.sha256()
            temp = None
            self.progress[key] = 0
            try:
                async with httpx.AsyncClient(proxy=proxy_url(proxy) or None, follow_redirects=True,
                                             timeout=90, trust_env=not proxy) as client:
                    async with client.stream("GET", url) as response:
                        response.raise_for_status()
                        from .config import exclusive_temp
                        with exclusive_temp(self.folder, ".model-", ".part") as handle:
                            temp = Path(handle.name)
                            async for chunk in response.aiter_bytes(1024 * 1024):
                                self.progress[key] += len(chunk)
                                if self.progress[key] > spec["sizeBytes"]:
                                    raise ValueError("模型大小超过锁定值。")
                                digest.update(chunk)
                                await asyncio.to_thread(handle.write, chunk)
                if self.progress[key] != spec["sizeBytes"] or digest.hexdigest() != spec["sha256"]:
                    raise ValueError("本地权重字节数或 SHA256 校验未通过。")
                temp.replace(path)
            except (OSError, httpx.HTTPError):
                raise RuntimeError("模型下载失败，请检查网络、代理及磁盘空间。") from None
            finally:
                self.progress.pop(key, None)
                if temp:
                    temp.unlink(missing_ok=True)
            return self.catalog()

    async def generate(self, key, prompt):
        spec, path = self.select(key)
        if not prompt.strip():
            raise ValueError("请输入内容。")
        async with self.busy:
            if not await asyncio.to_thread(self.valid, path, spec):
                raise ValueError("请先下载或重新校验本地模型。")
            if key.startswith("deepseek"):
                text = f"<｜User｜>{prompt}<｜Assistant｜>"
            else:
                text = f"<|im_start|>user\n{prompt} /no_think<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
            with tempfile.TemporaryDirectory(dir=self.folder) as work:
                source = Path(work) / "input.txt"
                source.write_text(text, encoding="utf-8", newline="\n")
                exe = required("llama-completion")
                proc = await asyncio.create_subprocess_exec(
                    exe, "-m", str(path.resolve()), "-f", str(source.resolve()), "-ngl", "0", "-t", "4",
                    "-c", "4096", "-n", "512", "--offline", "--no-conversation", "--no-display-prompt",
                    "--simple-io", "--no-warmup", "--no-context-shift", "--no-escape",
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    cwd=work, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                try:
                    output, _ = await asyncio.wait_for(proc.communicate(), 300)
                except TimeoutError:
                    raise RuntimeError("本地生成超过 5 分钟，请换用较小模型。") from None
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
            result = output.decode("utf-8", errors="replace").split("</think>")[-1].strip().removesuffix("[end of text]").strip()
            if proc.returncode or not result:
                raise RuntimeError("本地模型未生成有效内容，请核对内存、运行时或缩短输入。")
            return {"text": result}
