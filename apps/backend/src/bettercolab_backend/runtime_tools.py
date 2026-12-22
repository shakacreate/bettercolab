"""Use app-local tools in desktop releases. Development uses the existing PATH."""
import shutil
import sys
from pathlib import Path


def executable(name: str) -> str | None:
    if getattr(sys, "frozen", False):
        path = Path(sys.executable).resolve().parent / "runtime" / (name + ".exe")
        return str(path) if path.is_file() else None
    return shutil.which(name)


def required(name: str) -> str:
    if not getattr(sys, "frozen", False):
        return name
    path = executable(name)
    if not path:
        raise RuntimeError(f"缺少 {name}，请使用完整安装包。")
    return path
