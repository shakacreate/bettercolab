"""仅处理由本地画廊确认过的成片，不接受客户端提交的拼接文件路径。"""
from . import runtime_tools

import asyncio
import re
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

from .gallery_manager import _commit, _meta_dir
from .ws_hub import now_iso


def require_ffmpeg():
    exe = runtime_tools.executable("ffmpeg")
    if not exe:
        raise ValueError("未找到 FFmpeg，请将其加入系统路径后重启工作台。")
    return exe


async def _run(folder, *args):
    def execute():
        try:
            subprocess.run([require_ffmpeg(), "-nostdin", "-v", "error", "-n", *args],
                           cwd=folder, check=True, timeout=300, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("FFmpeg 处理失败，请检查分段编码、磁盘空间与文件完整性。") from None

    await asyncio.to_thread(execute)


def segments(gallery, directory, batch):
    found = {}
    for item in gallery.list_items(directory):
        if item.batchId == batch and item.segment and item.outputType == "video":
            found.setdefault(item.segment, item)
    return found


async def last_frame(gallery, directory, job):
    previous = segments(gallery, directory, job.batchId).get(job.segment - 1)
    if not previous:
        raise ValueError("前一分镜尚未成功回传，停止本段接力。")
    root = Path(directory).expanduser().resolve()
    target = _meta_dir(root) / f"{job.id}.png"
    # 从末尾附近解码，反向取一帧，保留本地文件供该分段独立重抽。
    await _run(root, "-sseof", "-1", "-i", previous.localPath, "-vf", "reverse",
               "-frames:v", "1", str(target))
    if not target.is_file() or not target.stat().st_size:
        raise RuntimeError("未提取到前一分镜的尾帧。")
    return str(target)


async def stitch(gallery, directory, batch):
    root = Path(directory).expanduser().resolve()
    parts = segments(gallery, root, batch)
    if 1 not in parts or sorted(parts) != list(range(1, parts[1].segmentCount + 1)):
        raise ValueError("缺少已回传的分镜，暂不能拼接。")
    clips = [parts[i] for i in sorted(parts)]
    names = [Path(clip.localPath).name for clip in clips]
    if any(not re.fullmatch(r"[a-zA-Z0-9_.-]+\.mp4", n) for n in names):
        raise ValueError("仅支持工作台生成的 MP4 分镜。")
    key = uuid4().hex
    target = root / f"chain_{key}.mp4"
    with (root / f"{key}.ffconcat").open("x", encoding="utf-8") as f:
        f.writelines(f"file '{n}'\n" for n in names)
    try:
        await _run(root, "-f", "concat", "-safe", "1", "-i", f.name, "-map", "0:v:0",
                   "-map", "0:a?", "-c", "copy", "-movflags", "+faststart", str(target))
        if not target.is_file() or not target.stat().st_size:
            raise RuntimeError("拼接未生成有效文件。")
    finally:
        Path(f.name).unlink(missing_ok=True)
    item = clips[0].model_copy(update={"id": key, "createdAt": now_iso(), "segment": None,
                                        "localPath": str(target), "driveBackedUp": False,
                                        "driveBackupPath": None, "favorite": False,
                                        "params": {"prompt": "连续分镜合片", "segments": [c.id for c in clips]}})
    _commit(_meta_dir(root) / f"{key}.json", item)
    return item
