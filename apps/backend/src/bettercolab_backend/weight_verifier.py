"""Drive manifest gate. Standard library only: the same code runs on Colab and in CI."""
import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath


TEMP_SUFFIXES = (".part", ".tmp", ".aria2")
CACHE_DIR_NAME = ".bettercolab-verify-cache"
_SAMPLE_BYTES = 64 << 10  # 64 KiB


def _is_link(entry):
    return (
        stat.S_ISLNK(entry.st_mode)
        or bool(getattr(entry, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    )


def _regular_size(path):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError("weight or sidecar is not a regular file: " + path.name)
    return entry.st_size


def _regular_stat(path):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError("weight or sidecar is not a regular file: " + path.name)
    return entry


def _temporary_size(path):
    # Even a dangling symlink or directory with a temporary suffix blocks
    # installation. Never follow it, count it as a prefix or delete it.
    try:
        item = path.lstat()
    except FileNotFoundError:
        return None
    return item.st_size if stat.S_ISREG(item.st_mode) else 0


def _paths(folder, variant):
    folder = Path(folder)
    if not variant["files"]:
        raise ValueError("empty weight manifest")
    # Resolve no links, including dangling ones. A path outside this Drive directory
    # must never be read, cleaned up or treated as a resume prefix.
    paths, ids, seen = [], set(), set()
    for spec in variant["files"]:
        rel = spec["driveRelativePath"]
        parts = rel.split("/")
        if (any(p in ("", ".", "..") for p in parts) or PureWindowsPath(rel).drive
                or "\\" in rel or "\x00" in rel or parts[-1] != spec["filename"]
                or rel.lower().endswith(TEMP_SUFFIXES) or rel in seen or spec["id"] in ids
                or type(spec["sizeBytes"]) is not int or spec["sizeBytes"] < 1
                or ("sha256" in spec and not re.fullmatch(r"[a-fA-F0-9]{64}", spec["sha256"]))):
            raise ValueError("invalid or duplicate manifest entry")
        path = folder.joinpath(*parts)
        if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in path.parents):
            raise ValueError("symbolic link in Drive directory")
        ids.add(spec["id"])
        seen.add(rel)
        paths.append((spec, path))
    return paths


_HASH_REPORT_STEP = 1 << 30  # 每 1 GiB 上报一次哈希进度


def _digest_matches(path, spec, *, on_chunk=None, chunk_report_bytes=None):
    if "sha256" not in spec:
        return True
    step = chunk_report_bytes or _HASH_REPORT_STEP
    read_size = min(4 << 20, step)
    total = spec.get("sizeBytes") or 0
    done = 0
    next_report = step
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(read_size):
            digest.update(block)
            done += len(block)
            if on_chunk is not None and total > 0 and done >= next_report:
                on_chunk(min(done, total), total)
                while next_report <= done:
                    next_report += step
    return digest.hexdigest() == spec["sha256"].lower()


def _sample_digest(path, size):
    """计算文件首、中、尾各 64 KiB 采样 SHA256，用于快速识别同大小同时间篡改。"""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        if size <= _SAMPLE_BYTES * 3:
            while block := f.read(64 << 10):
                digest.update(block)
        else:
            digest.update(f.read(_SAMPLE_BYTES))
            mid = max(0, (size // 2) - (_SAMPLE_BYTES // 2))
            f.seek(mid)
            digest.update(f.read(_SAMPLE_BYTES))
            tail = max(0, size - _SAMPLE_BYTES)
            f.seek(tail)
            digest.update(f.read(_SAMPLE_BYTES))
    return digest.hexdigest()


def _safe_cache_paths(folder, manifest, variant):
    root = Path(folder)
    mid = manifest.get("id", "")
    vid = variant.get("id", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", mid) or not re.fullmatch(r"[A-Za-z0-9._-]+", vid):
        return None, None
    if root.exists():
        try:
            if _is_link(root.lstat()):
                return None, None
        except OSError:
            return None, None
    cache_dir = root / CACHE_DIR_NAME
    receipt_path = cache_dir / f"{mid}__{vid}.json"
    return cache_dir, receipt_path


def _load_receipt(folder, manifest, variant):
    cache_dir, receipt_path = _safe_cache_paths(folder, manifest, variant)
    if cache_dir is None or receipt_path is None:
        return {}
    try:
        dir_st = cache_dir.lstat()
        if _is_link(dir_st) or not stat.S_ISDIR(dir_st.st_mode):
            return {}
        file_st = receipt_path.lstat()
        if _is_link(file_st) or not stat.S_ISREG(file_st.st_mode):
            return {}
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        entries = raw.get("files")
        return entries if isinstance(entries, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_receipt(folder, manifest, variant, entries):
    cache_dir, receipt_path = _safe_cache_paths(folder, manifest, variant)
    if cache_dir is None or receipt_path is None:
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        dir_st = cache_dir.lstat()
        if _is_link(dir_st) or not stat.S_ISDIR(dir_st.st_mode):
            return
        if receipt_path.exists():
            file_st = receipt_path.lstat()
            if _is_link(file_st) or not stat.S_ISREG(file_st.st_mode):
                return
        tmp_path = cache_dir / f".{manifest['id']}__{variant['id']}.{os.getpid()}.tmp"
        payload = {
            "modelId": manifest["id"],
            "variantId": variant["id"],
            "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "files": entries,
        }
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, receipt_path)
    except OSError:
        return


def _build_receipt_entry(path, spec, stat_info):
    return {
        "size": stat_info.st_size,
        "mtimeNs": stat_info.st_mtime_ns,
        "sha256": spec["sha256"].lower() if "sha256" in spec else "",
        "sampleSha256": _sample_digest(path, stat_info.st_size),
    }


def _fast_receipt_matches(path, spec, stat_info, entry):
    if not isinstance(entry, dict):
        return False
    expected_sha = spec["sha256"].lower() if "sha256" in spec else ""
    if (
        entry.get("size") != stat_info.st_size
        or entry.get("mtimeNs") != stat_info.st_mtime_ns
        or entry.get("sha256") != expected_sha
        or not isinstance(entry.get("sampleSha256"), str)
    ):
        return False
    try:
        return _sample_digest(path, stat_info.st_size) == entry["sampleSha256"]
    except OSError:
        return False


def record_verified_file(folder, manifest, variant, spec, path):
    """在下载或全量校验成功后，原子记录轻量校验凭证供后续重连秒级校验。"""
    stat_info = _regular_stat(path)
    if stat_info is None or stat_info.st_size != spec["sizeBytes"]:
        return
    entries = _load_receipt(folder, manifest, variant)
    entries[spec["driveRelativePath"]] = _build_receipt_entry(path, spec, stat_info)
    _save_receipt(folder, manifest, variant, entries)


def _sidecars(path):
    return tuple(path.with_name(path.name + suffix) for suffix in TEMP_SUFFIXES)


def verify_weights(folder, manifest, variant, *, deep=False, on_progress=None):
    """folder is the configured Drive models root, not a variant subdirectory."""
    files = []
    needed = 0
    item_paths = _paths(folder, variant)
    total = len(item_paths)
    receipt_entries = {} if deep else _load_receipt(folder, manifest, variant)
    updated_entries = dict(receipt_entries)
    receipt_dirty = False

    for idx, (spec, path) in enumerate(item_paths, start=1):
        expected = spec["sizeBytes"]
        stat_info = _regular_stat(path)
        actual = stat_info.st_size if stat_info is not None else None
        tmp = [_temporary_size(p) for p in _sidecars(path)]
        residual = any(size is not None for size in tmp)
        rel = spec["driveRelativePath"]
        mode = "meta"

        if residual:
            status = "partial_residual"
        elif actual is None:
            status = "missing"
        elif actual != expected:
            status = "size_mismatch"
        elif "sha256" in spec:
            if not deep and _fast_receipt_matches(path, spec, stat_info, receipt_entries.get(rel)):
                mode = "fast"
                status = "verified"
            else:
                mode = "full"
                if on_progress is not None:
                    on_progress({
                        "event": "verify.progress",
                        "index": idx,
                        "total": total,
                        "filename": spec["filename"],
                        "mode": "full",
                        "status": "hashing",
                        "bytesDone": 0,
                        "bytesTotal": expected,
                        "percent": 0.0,
                    })

                def _emit_chunk(done, total_bytes):
                    if on_progress is not None:
                        on_progress({
                            "event": "verify.progress",
                            "index": idx,
                            "total": total,
                            "filename": spec["filename"],
                            "mode": "full",
                            "status": "hashing",
                            "bytesDone": done,
                            "bytesTotal": total_bytes,
                            "percent": round(done * 100.0 / total_bytes, 1),
                        })

                if _digest_matches(path, spec, on_chunk=_emit_chunk if on_progress is not None else None):
                    status = "verified"
                    updated_entries[rel] = _build_receipt_entry(path, spec, stat_info)
                    # 每算完 1 个大文件立即落盘凭证，中途断开也不浪费已算成果
                    _save_receipt(folder, manifest, variant, updated_entries)
                    receipt_dirty = False
                else:
                    status = "hash_mismatch"
        else:
            status = "verified"

        if status != "verified" and rel in updated_entries:
            updated_entries.pop(rel, None)
            receipt_dirty = True

        if status != "verified":
            # Incorrect (including oversized) final files are replaced, never
            # blindly used as resume prefixes. A valid-sized final with a stale
            # sidecar needs cleanup first, even when zero bytes are outstanding.
            prefix = tmp[0] or 0
            if actual != expected or status == "hash_mismatch":
                needed += expected - (prefix if 0 < prefix < expected else 0)
        files.append({
            "fileId": spec["id"], "filename": spec["filename"], "drivePath": path.as_posix(),
            "expectedBytes": expected, "actualBytes": actual if actual is not None else 0,
            "hasPartFile": residual, "status": status,
        })
        if on_progress is not None:
            on_progress({
                "event": "verify.progress",
                "index": idx,
                "total": total,
                "filename": spec["filename"],
                "mode": mode,
                "status": status,
            })

    if receipt_dirty:
        _save_receipt(folder, manifest, variant, updated_entries)

    count = sum(f["status"] == "verified" for f in files)
    report = {
        "modelId": manifest["id"], "variantId": variant["id"], "passed": count == len(files),
        "verifiedCount": count, "totalCount": len(files), "missingBytes": needed, "files": files,
        "checkedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if not report["passed"]:
        report["blockReason"] = f"{len(files) - count} 个权重未通过完整性校验，请补齐后重试。"
    return report
