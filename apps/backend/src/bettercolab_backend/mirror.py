"""Bounded streaming into an app-owned, descriptor-pinned model cache, never the gallery."""
import asyncio
import hashlib
import os
import stat
from pathlib import Path, PurePosixPath

from .cleanup import cleanup_weights, _leaf, _link


def _info(name, parent_fd):
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if _link(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError("本地权重缓存包含链接或非普通文件。")
    return st


def _hash_matches(file, spec):
    if "sha256" not in spec:
        return True
    file.seek(0)
    return hashlib.file_digest(file, "sha256").hexdigest() == spec["sha256"].lower()


async def mirror_verified(provider, cache_root, output_dir, drive_root, manifest, variant):
    """Caller has already verified every remote file and holds the service's mutation guard."""
    root = Path(cache_root)
    await asyncio.to_thread(cleanup_weights, root, manifest, variant, False,
                            [Path(output_dir).expanduser().resolve()], True)
    for spec in variant["files"]:
        target = root / spec["driveRelativePath"]
        with _leaf(target.parent, create=True) as d:
            final = target if d is None else target.name
            stage = (target.with_name(target.name + ".part") if d is None else target.name + ".part")
            if any(_info(target.with_name(target.name + ext) if d is None else target.name + ext, d)
                   for ext in (".tmp", ".aria2")):
                raise ValueError("本地缓存包含其他下载器的残片；请先清理。")
            current = _info(final, d)
            flags = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            if current and current.st_size == spec["sizeBytes"] and _info(stage, d) is None:
                with os.fdopen(os.open(final, os.O_RDONLY | flags, dir_fd=d), "rb") as file:
                    if await asyncio.to_thread(_hash_matches, file, spec):
                        continue
            _info(stage, d)
            with os.fdopen(os.open(stage, os.O_RDWR | os.O_CREAT | flags, 0o600, dir_fd=d), "r+b") as file:
                st = os.fstat(file.fileno())
                leaf = _info(stage, d)
                if (not leaf or not os.path.samestat(st, leaf) or _link(st)
                        or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1):
                    raise ValueError("本地回传临时文件不安全。")
                expected, offset = spec["sizeBytes"], st.st_size
                # Prefixes are reused only with a trusted full-file digest.
                if offset > expected or (offset and "sha256" not in spec) or (
                    offset == expected and not await asyncio.to_thread(_hash_matches, file, spec)
                ):
                    offset = 0
                    file.truncate(0)
                file.seek(offset)
                if offset < expected:
                    remote = str(PurePosixPath(drive_root) / spec["driveRelativePath"])
                    await provider.stream_weight(remote, file, offset, expected)
                file.flush()
                os.fsync(file.fileno())
                if os.fstat(file.fileno()).st_size != expected or not await asyncio.to_thread(_hash_matches, file, spec):
                    file.truncate(0)
                    raise ValueError("本地回传字节数或 SHA-256 未通过；未发布权重。")
                staged = os.fstat(file.fileno())
            checked = _info(stage, d)
            if not checked or not os.path.samestat(checked, staged):
                raise ValueError("本地回传临时文件在校验后发生变化。")
            _info(final, d)
            os.replace(stage, final, src_dir_fd=d, dst_dir_fd=d)
