"""Persist only bounded failure codes. Never write remote output or user inputs."""
import json
import os
import re
from threading import Lock
from pathlib import Path
from .config import exclusive_temp

_HINTS = {
    "PIN_DIR": (r"pin=probe-unwritable\b|SSH 目录不可写|SSH 和临时目录不可写", "本机无法创建或清理 SSH 探测文件。"),
    "PIN_WRITE": (r"pin=(?:probe-write-failed|save-failed)\b", "主机记录写入失败，请检查应用目录写权限。"),
    "PIN_READ": (r"pin=probe-unreadable\b", "主机记录无法读取。"),
    "PIN_ALIAS": (r"probe=alias-mismatch\b", "探测文件中的主机别名不匹配。"),
    "PIN_EMPTY": (r"pin=no-key\b", "没有取得有效的 SSH 主机记录。"),
    "PIN_CONFLICT": (r"pin=(?:host-key-conflict|multiple-keys|unconfirmed-relay)\b", "主机身份冲突或未确认，已阻止连接。"),
    "PIN_PROTOCOL": (r"pin=(?:config-error|parse-failed|negotiation-failed)\b", "SSH 参数、协商或主机记录解析失败。"),
    "SSH_BUSY": (r"SSH.*(?:429|限流)", "SSH 限流，请等待冷却结束。"),
    "SSH_LINK": (r"pin=(?:network-error|timeout)\b", "SSH 握手超时或连接中断。"),
    "NO_GPU": (r"GPU_UNAVAILABLE|NO_CAPACITY|ACCELERATOR_UNAVAILABLE", "所选显卡暂时不可用，可手动换卡。"),
    "NOT_ALLOCATED": (r"这次没拿到.*503", "本轮未分配到 GPU，已核对无实例、无计费。"),
    "DISK": (r"no space left|disk quota|ENOSPC", "实例磁盘空间不足，检查 SSD 和 Drive 可用空间。"),
    "OOM": (r"out of memory|显存不足|显存低于", "显存不足，请降低模型规格。"),
    "WHEEL": (r"no matching distribution|could not find a version|requires.python|no solution found", "锁定依赖没有兼容的 wheel，请核对实例 Python 版本。"),
    "IMPORT": (r"ModuleNotFoundError|ImportError|undefined symbol|version conflict|has requirement|is not installed", "锁定依赖缺失或版本不兼容，请查看安装自检。"),
    "CUDA": (r"cuda|libcud|nvidia-smi", "请检查 GPU、驱动和 CUDA 兼容性。"),
    "PORT": (r"address already in use|BC_PORT_BUSY", "远端 8188 端口被占用，未终止其他进程。"),
    "GIT": (r"fatal:|git fetch|early EOF", "锁定仓库拉取失败，请检查云机到代码仓库的网络。"),
    "SSH": (r"ssh|隧道|host.key", "转发失败，请检查当前实例 SSH 连接。"),
    "NETWORK": (r"timed? ?out|超时|connection reset|http.*50[234]|temporary failure", "网络或服务超时，请在原实例重试。"),
    "UNKNOWN": ("", "未识别具体原因，请保存本次运行日志。"),
}
_STAGES = {"deploy": "安装锁定环境", "tunnel": "引擎启动", "verify": "权重校验",
           "download": "下载或备份", "instance": "实例连接", "drive": "Drive 挂载", "auth": "授权"}


def category(text):
    for key in _HINTS:
        if f"[{key}]" in text:
            return key
    return next(k for k, (pattern, _) in _HINTS.items() if re.search(pattern, text, re.I))


def hint(code):
    return _HINTS[code][1]


class History:
    def __init__(self, root):
        self.path = Path(root) / "failure-codes.json"
        self.rows = []
        self._save_lock = Lock()
        try:
            if self.path.is_symlink() or self.path.stat().st_size > 8192:
                return
            for stamp, stage, code in json.loads(self.path.read_bytes())[-32:]:
                if (stage in _STAGES and code in _HINTS and
                        re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", stamp)):
                    self.rows.append((stamp, stage, code))
        except (ValueError, TypeError, OSError, KeyError, RecursionError):
            pass

    def remember(self, stamp, stage, text):
        if stage == "google":
            stage = "instance"
        if stage not in _STAGES:
            return
        self.rows = (self.rows + [(stamp, stage, category(text))])[-32:]
        return self.rows

    def record(self, stamp, stage, text):
        self.save(self.remember(stamp, stage, text))

    def save(self, rows):
        if rows is None:
            return
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with exclusive_temp(self.path.parent, ".failures-", ".tmp") as f:
                tmp = Path(f.name)
                f.write(json.dumps(rows).encode())
            with self._save_lock:
                if rows is self.rows:
                    os.replace(tmp, self.path)
                    tmp = None
        except OSError:
            pass
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def clear(self):
        with self._save_lock:
            self.rows = []
            self.path.unlink(missing_ok=True)

    def messages(self):
        for stamp, stage, code in self.rows:
            yield stamp, f"历史故障 · {_STAGES[stage]} [{code}] {hint(code)}"
