"""Local artifact publication and a restart-safe JSON gallery index."""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .recipe_manager import is_safe_model_id
from .models import GalleryItem, GenerationJob

EXTENSIONS = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".avif", ".bmp", ".tiff"},
    "video": {".mp4", ".mov", ".mkv", ".webm", ".gif", ".avi", ".webp"},
    "audio": {".wav", ".flac", ".ogg", ".opus", ".mp3", ".m4a", ".aac"},
}


@dataclass(frozen=True)
class Artifact:
    filename: str
    remote_path: str


def _meta_dir(root: Path) -> Path:
    dest = root / "bettercolab_meta"
    if dest.is_symlink() or dest.resolve().parent != root:
        raise ValueError("作品索引目录不能是外部链接。")
    return dest


def _commit(meta: Path, item: GalleryItem) -> None:
    """Even after a process crash readers see either old or new JSON, never half."""
    fd, tmp = tempfile.mkstemp(dir=meta.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(item.model_dump_json(exclude_none=True, indent=2).encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, meta)
    finally:
        Path(tmp).unlink(missing_ok=True)


class GalleryManager:
    async def save(self, engine, artifact: Artifact, job: GenerationJob, manifest: dict,
                   output_dir: str | Path, backup: bool, hub) -> GalleryItem:
        if not is_safe_model_id(job.modelId) or not re.fullmatch(r"[a-zA-Z0-9_-]+", job.id):
            raise ValueError("非法作品标识。")
        suffix = Path(artifact.filename).suffix.lower()
        if suffix not in EXTENSIONS[job.outputType]:
            raise ValueError("成品类型与所选任务不符。")
        root = Path(output_dir).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        index = _meta_dir(root)
        index.mkdir(exist_ok=True)
        meta = index / f"{job.id}.json"
        if meta.exists():
            raise FileExistsError("已存在同任务的作品，不覆盖。")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S_%fZ")
        seed = job.params.get("seed")
        tag = str(seed) if type(seed) is int else "na"
        name = f"{stamp}_{job.modelId}_seed{tag}_{job.id}{suffix}"
        target = root / name
        # The SSH transport publishes to a previously absent destination. Give it
        # a new leaf in a private staging directory on this same filesystem.
        with tempfile.TemporaryDirectory(dir=root, prefix=".bc-export-") as staging:
            tmp = Path(staging) / "result.part"
            await engine.download(artifact, tmp)
            if not tmp.is_file() or tmp.is_symlink() or tmp.stat().st_size == 0:
                raise RuntimeError("推理引擎返回空文件。")
            # Reserve a unique name even on filesystems without hard links.
            target.touch(exist_ok=False)
            try:
                os.replace(tmp, target)
            except BaseException:
                target.unlink(missing_ok=True)
                raise
        item = GalleryItem(
            id=job.id, modelId=job.modelId, modelName=manifest["name"],
            variantId=job.variantId, taskId=job.taskId, outputType=job.outputType,
            localPath=str(target), driveBackedUp=False, params=job.params,
            recipeVersion=manifest["recipeVersion"], createdAt=job.createdAt,
        )
        job.localOutputPath = str(target)
        _commit(meta, item)
        if backup:
            destination = f"/content/drive/MyDrive/BetterColab/outputs/{job.modelId}/{name}"
            try:
                await engine.backup(artifact, destination)
            except Exception as exc:
                # A failed optional backup must not invalidate or hide the local work.
                await hub.log("WARN", "gallery", f"任务 {job.id} 已保存至本地，Drive 备份失败：{exc}")
            else:
                item.driveBackedUp = True
                item.driveBackupPath = destination
                job.driveBackupPath = destination
                _commit(meta, item)
        return item

    def list_items(self, output_dir: str | Path) -> list[GalleryItem]:
        root = Path(output_dir).expanduser().resolve()
        index = _meta_dir(root)
        items = []
        for record in index.glob("*.json"):
            try:
                if record.is_symlink():
                    continue
                item = GalleryItem.model_validate_json(record.read_bytes())
                local = Path(item.localPath)
                if (item.id == record.stem and local.is_file() and not local.is_symlink()
                        and local.resolve().parent == root):
                    items.append(item)
            except (ValueError, OSError, RuntimeError):
                # Skip only the stale/corrupt entry; leave the user's files intact.
                continue
        return sorted(items, key=lambda item: item.createdAt, reverse=True)
