"""Local artifact publication and a restart-safe JSON gallery index."""

from __future__ import annotations

import os
import json
import hashlib
import base64
from pathlib import PurePosixPath
import re
from uuid import uuid4
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .config import io_path, display_path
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
    tmp = meta.parent / f"{uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(item.model_dump_json(exclude_none=True, indent=2).encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, meta)
    finally:
        Path(tmp).unlink(missing_ok=True)


def desktop_exports(state):
    # Same per-user directory the Windows desktop has already validated for WebView2.
    # Never assume a drive letter, project checkout, admin token or global write access.
    try:
        config = Path(state) / "desktop-cache.txt"
        if config.is_symlink() or config.stat().st_size > 4096:
            return None
        path = Path(config.read_text("utf-8-sig").strip())
        home = Path.home().resolve()
        if not path.is_absolute() or not path.is_relative_to(home) or path.is_symlink():
            return None
        real = path.resolve(strict=True)
        if real != home and real.is_relative_to(home) and real.is_dir():
            target = real / "Exports"
            if target.resolve().parent == real and not target.is_symlink():
                return target
    except (OSError, ValueError, UnicodeError):
        pass
    return None


class GalleryManager:
    def __init__(self, state=None, auth=None):
        self.state = state
        self.auth = auth
        self.pending = {}

    def roots(self, primary, *, include_legacy=False):
        root = io_path(primary).resolve()
        yield root
        if not self.state:
            return
        standard = os.name == "nt" and Path(self.state) == Path.home() / ".bettercolab"
        from .config import work_dirs
        options = [p.parent / "Exports" for p in work_dirs(self.state)
                   if p.name == "State"] if standard else []
        if standard:
            options.append(Path.home() / "Downloads" / "BetterColab")
        try:
            option = Path((Path(self.state) / "fallback-output.txt").read_text("utf-8-sig").strip())
            if option.is_absolute() and (not standard or include_legacy):
                options.append(option)
        except OSError:
            pass
        if standard:
            app_dir = desktop_exports(self.state)
            if app_dir:
                options.append(app_dir)
        if standard and include_legacy:
            options += [Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BetterColab" / "Recovered",
                        Path.home() / "Downloads" / "BetterColab-Recovered"]
        seen = {root}
        for path in options:
            if path not in seen and not path.is_symlink():
                seen.add(path)
                yield io_path(path)

    def probe(self, primary):
        reasons = []
        for root in self.roots(primary):
            phase = "创建成品目录"
            try:
                root.mkdir(parents=True, exist_ok=True)
                phase = "创建画廊索引"
                index = _meta_dir(root)
                index.mkdir(exist_ok=True)
                for folder in (root, index, root / "bettercolab_pending"):
                    if folder.is_symlink() or folder.resolve().parent != root and folder != root:
                        raise ValueError("目录链接")
                    folder.mkdir(exist_ok=True)
                    phase = "创建临时目录" if folder == root else "创建索引临时目录"
                    stage = folder / (".bc-export-" + uuid4().hex)
                    stage.mkdir(mode=0o700)
                    try:
                        part = stage / "result.part"
                        final = stage / "result"
                        phase = "写入文件"
                        with part.open("xb") as f:
                            f.write(b"BC")
                            f.flush()
                            os.fsync(f.fileno())
                        phase = "重命名文件"
                        part.rename(final)
                        phase = "读取文件"
                        if final.read_bytes() != b"BC":
                            raise OSError("readback")
                        phase = "清理临时文件"
                    finally:
                        part.unlink(missing_ok=True)
                        final.unlink(missing_ok=True)
                        stage.rmdir()
                return {"path": display_path(root), "fallback": bool(reasons), "errors": reasons}
            except (OSError, ValueError) as e:
                reasons.append(f"{root} · {phase} · {type(e).__name__} {getattr(e,'winerror',None) or getattr(e,'errno','')}")
        return {"path": "", "fallback": False, "errors": reasons}

    def account(self):
        from .recovery import _account
        try:
            return _account(self.auth)
        except (ValueError, AttributeError):
            return ""

    def _records(self, primary):
        for root in self.roots(primary, include_legacy=True):
            yield root / "bettercolab_pending"

    def restore(self, primary):
        account = self.account()
        if not account:
            return
        for folder in self._records(primary):
            if folder.is_symlink() or folder.resolve().parent != folder.parent:
                continue
            for f in folder.glob("*.json"):
                try:
                    if f.is_symlink() or f.stat().st_size > 1024**2 or f.stem in self.pending:
                        continue
                    raw = json.loads(f.read_bytes())
                    job = GenerationJob.model_validate(raw["job"])
                    if (raw["account"] != account or job.id != f.stem or not re.fullmatch("[a-f0-9]{32}",job.id)
                            or not is_safe_model_id(job.modelId) or not job.driveBackupPath):
                        continue
                    name = PurePosixPath(job.driveBackupPath).name
                    if (job.driveBackupPath != f"/content/drive/MyDrive/BetterColab/outputs/{job.modelId}/{name}"
                            or not Path(name).stem.endswith("_"+job.id)
                            or not re.fullmatch(r"[\w.-]+",name) or Path(name).suffix not in EXTENSIONS[job.outputType]):
                        continue
                    self.pending[job.id] = (account, job, None, None)
                except (OSError, ValueError, KeyError, TypeError):
                    continue

    def forget(self, primary, key):
        self.pending.pop(key, None)
        if not re.fullmatch("[a-f0-9]{32}", key):
            return
        for folder in self._records(primary):
            try:
                if not folder.is_symlink():
                    (folder / (key+".json")).unlink(missing_ok=True)
            except OSError:
                pass

    def remember(self, primary, job, artifact, engine):
        account = self.account()
        self.pending[job.id] = (account, job, artifact, getattr(engine,"_adapter",engine))
        if not account or not job.driveBackupPath or not re.fullmatch("[a-f0-9]{32}",job.id):
            return
        for root in self.roots(primary):
            folder = root / "bettercolab_pending"
            try:
                if folder.is_symlink():
                    continue
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / (job.id+".json")
                tmp = folder / (uuid4().hex+".tmp")
                with tmp.open("x", encoding="utf8") as f:
                    json.dump(dict(account=account, job=job.model_dump(mode="json",exclude_none=True)), f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
                return
            except OSError:
                continue

    async def save(self, engine, artifact, job, manifest, output_dir, backup, hub):
        if not is_safe_model_id(job.modelId) or not re.fullmatch(r"[a-zA-Z0-9_-]+", job.id):
            raise ValueError("非法作品标识。")
        suffix = Path(artifact.filename).suffix.lower()
        if suffix not in EXTENSIONS[job.outputType]:
            raise ValueError("成品类型与所选任务不符。")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S_%fZ")
        seed = job.params.get("seed")
        tag = str(seed) if type(seed) is int else "na"
        name = f"{stamp}_{job.modelId}_seed{tag}_{job.id}{suffix}"
        if job.driveBackupPath:
            name = PurePosixPath(job.driveBackupPath).name
        elif backup:
            destination = f"/content/drive/MyDrive/BetterColab/outputs/{job.modelId}/{name}"
            try:
                await engine.backup(artifact, destination)
                job.driveBackupPath = destination
                await hub.log("INFO", "gallery", "Drive 成品已校验，正在回传本地。")
            except Exception as exc:
                await hub.log("WARN", "gallery", f"Drive 备份失败，继续抢救本地副本（{type(exc).__name__}）。")
        if job.driveBackupPath:
            job.cloudState = "saved"
        elif backup:
            job.cloudState = "failed"
        if not isinstance(engine, DriveDownload):
            self.remember(output_dir, job, artifact, engine)
        errors = []
        for root in self.roots(output_dir):
            try:
                item = await self._publish(engine, artifact, job, manifest, root, name)
            except FileExistsError:
                raise
            except OSError as e:
                errors.append(f"{type(e).__name__} {getattr(e,'winerror',None) or e.errno}")
                await hub.log("WARN","gallery",f"写入受阻（{errors[-1]}），检查备用目录。")
                continue
            if errors:
                await hub.log("WARN","gallery",f"已保存到备用目录 {display_path(root)}")
            self.forget(output_dir,job.id)
            return item
        where = "Drive 已保存。" if job.driveBackupPath else "请保留原实例。"
        raise PermissionError(f"请检查文件夹权限，本地目录均不可写（{', '.join(errors)}）。{where}可重新下载，无需重跑。")

    async def _publish(self, engine, artifact, job, manifest, root, name):
        root.mkdir(parents=True, exist_ok=True)
        index = _meta_dir(root)
        index.mkdir(exist_ok=True)
        meta = index / f"{job.id}.json"
        if meta.exists():
            raise FileExistsError("已存在同任务的作品，不覆盖。")
        target = root / name
        staging = root / (".bc-export-" + uuid4().hex)
        staging.mkdir(mode=0o700)
        tmp = staging / "result.part"
        try:
            await engine.download(artifact, tmp)
            if not tmp.is_file() or tmp.is_symlink() or tmp.stat().st_size == 0:
                raise RuntimeError("推理引擎返回空文件。")
            if job.outputSha256:
                def checksum():
                    with tmp.open("rb") as stream:
                        return hashlib.file_digest(stream, "sha256").hexdigest()
                import asyncio
                if tmp.stat().st_size != job.outputBytes or await asyncio.to_thread(checksum) != job.outputSha256:
                    raise RuntimeError("成品 SHA-256 与云端回执不一致，请重新下载。")
            # Reserve a unique name even on filesystems without hard links.
            target.touch(exist_ok=False)
            try:
                os.replace(tmp, target)
            except BaseException:
                target.unlink(missing_ok=True)
                raise
        finally:
            tmp.unlink(missing_ok=True)
            staging.rmdir()
        item = GalleryItem(
            **({"segment": job.segment, "segmentCount": job.segmentCount} if job.segment else {}),
            **({"batchId": job.batchId} if job.batchId else {}), id=job.id, modelId=job.modelId, modelName=manifest["name"],
            variantId=job.variantId, taskId=job.taskId, outputType=job.outputType,
            localPath=display_path(target), driveBackedUp=bool(job.driveBackupPath), **({"driveBackupPath":job.driveBackupPath} if job.driveBackupPath else {}), params=job.params,
            recipeVersion=manifest["recipeVersion"], createdAt=job.createdAt,
        )
        try:
            _commit(meta, item)
        except OSError:
            # Never remove a successfully returned video just because its index failed.
            raise RuntimeError(f"本地文件已保留在 {target}，画廊索引写入失败。")
        job.localOutputPath = display_path(target)
        return item

    def change(self, output_dir, ids, action):
        root = io_path(output_dir).resolve()
        index = _meta_dir(root)
        items = {item.id: item for item in self.list_items(root)}
        chosen = [items.get(key) for key in set(ids)]
        if not all(chosen):
            raise ValueError("部分作品已移除，请刷新画廊。")
        for item in chosen:
            root = io_path(Path(item.localPath).parent)
            meta = _meta_dir(root) / f"{item.id}.json"
            if action != "archive":
                item.favorite = action == "favorite"
                _commit(meta, item)
            elif not item.favorite:
                path = root / Path(item.localPath).name
                if not re.fullmatch(r"[a-f0-9]{32}", item.id) or not path.stem.endswith("_" + item.id):
                    raise ValueError("仅可整理由工作台生成的文件。")
                # 使用独立可恢复目录，只移动本地副本，保留配方及云端备份。
                trash = root / "bettercolab_trash"
                if trash.is_symlink() or trash.resolve().parent != root:
                    raise ValueError("废片目录不能是外部链接。")
                trash.mkdir(exist_ok=True)
                dest = trash / item.id
                dest.mkdir()
                path.rename(dest / path.name)
                try:
                    meta.rename(dest / meta.name)
                except OSError:
                    (dest / path.name).rename(path)
                    raise
        return self.list_items(root)

    def list_items(self, output_dir: str | Path) -> list[GalleryItem]:
        return sorted([item for root in self.roots(output_dir, include_legacy=True) for item in self._items(root)],
                      key=lambda item: item.createdAt, reverse=True)

    def _items(self, root):
        index = _meta_dir(root)
        items = []
        for record in index.glob("*.json"):
            try:
                if record.is_symlink():
                    continue
                item = GalleryItem.model_validate_json(record.read_bytes())
                local = io_path(Path(item.localPath).parent) / Path(item.localPath).name
                if (item.id == record.stem and local.is_file() and not local.is_symlink()
                        and local.resolve().parent == root):
                    items.append(item)
            except (ValueError, OSError, RuntimeError):
                # Skip only the stale/corrupt entry; leave the user's files intact.
                continue
        return sorted(items, key=lambda item: item.createdAt, reverse=True)

class DriveDownload:
    """Retrieve a recorded Drive file via the mounted account, without opening a new SSH server."""
    def __init__(self, provider, path):
        self.provider, self.path = provider, path
        self.generation = getattr(provider, "_generation", None)
        self.owner = self._owner()

    def _owner(self):
        auth = getattr(self.provider, "auth", None)
        if auth is not None:
            from .recovery import _account
            return _account(auth)

    async def download(self, artifact, target):
        offset = 0
        digest = hashlib.sha256()
        with target.open("xb") as dst:
            while True:
                if self.owner != self._owner() or self.generation != getattr(self.provider, "_generation", None):
                    raise RuntimeError("账号或实例变化，已停止回传。")
                script = f"""
from pathlib import Path
import base64, hashlib, os
def _read_saved():
    p = Path({self.path!r})
    base = Path('/content/drive/MyDrive/BetterColab/outputs')
    if not os.path.ismount('/content/drive') or not p.resolve().is_relative_to(base) or p.is_symlink():
        raise ValueError('invalid Drive path')
    with p.open('rb') as f:
        f.seek({offset})
        data = f.read(1024*1024)
    if data:
        print('BC_DATA',base64.b64encode(data).decode())
    else:
        with p.open('rb') as f:
            h=hashlib.sha256()
            for chunk in iter(lambda:f.read(1024*1024), b''): h.update(chunk)
        print('BC_END',h.hexdigest())
_read_saved()
"""
                result = await self.provider.run(script,timeout=300)
                lines = [s for s in result.splitlines() if s.startswith(("BC_END ","BC_DATA "))]
                if len(lines)!=1:
                    raise RuntimeError("Drive 回传中断，请重试。")
                tag, value = lines[0].split(" ",1)
                if tag == "BC_END":
                    if not offset or digest.hexdigest()!=value:
                        raise RuntimeError("Drive 回传校验失败，请重试。")
                    dst.flush()
                    os.fsync(dst.fileno())
                    return
                data = base64.b64decode(value,validate=True)
                if not data:
                    raise RuntimeError("Drive 分片无效。")
                offset += dst.write(data)
                digest.update(data)


def storage_check(config):
    """Local-only diagnostic. Writes exclusively inside disposable job directories."""
    import tempfile
    from .config import probe_dir, work_dirs
    result = GalleryManager(config.state_dir).probe(config.get().localOutputDir)
    checks = {}
    for folder in work_dirs(config.state_dir):
        checks[str(folder)] = {
            "active": probe_dir(folder), "host": probe_dir(folder / "ssh"),
            "pending": probe_dir(folder / "bettercolab_pending"),
        }
    temp = probe_dir(Path(tempfile.gettempdir()).resolve())
    # Exercise file types and rename semantics used by recovery and OpenSSH,
    # including inside a one-file build without reading any private keys.
    from .ssh_transport import _verify_probe_writable
    for path, group in checks.items():
        if any(group.values()):
            continue
        folder = Path(path)
        phase = "SSH 主机公钥"
        try:
            _verify_probe_writable(folder / "ssh" / (uuid4().hex + ".known_hosts"))
            phase = "恢复记录"
            with tempfile.TemporaryDirectory(dir=folder) as test:
                entry = Path(test) / "active-comfy.json"
                tmp = entry.with_suffix(".tmp")
                tmp.write_bytes(b"{}")
                tmp.rename(entry)
                if json.loads(entry.read_bytes()) != {}:
                    raise OSError("readback")
        except OSError as exc:
            group["detail"] = f"{phase} {type(exc).__name__} {getattr(exc, 'winerror', None) or exc.errno}"
    ok = bool(result["path"] and not temp and any(not any(v.values()) for v in checks.values()))
    return dict(**result, state=checks, temp=temp, ok=ok)
