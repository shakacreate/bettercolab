"""Manifest-scoped deletion. Standard library only; same scanner on Colab and locally.

The caller supplies a private model-cache root, not a user-supplied target path.
No recursive deletion, wildcard deletion or following filesystem links.
"""
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path


def _overlaps(a, b):
    a, b = Path(a).resolve(), Path(b).resolve()
    return a == b or a in b.parents or b in a.parents


def _link(st):
    return (stat.S_ISLNK(st.st_mode) or
            bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


@contextmanager
def _windows_directory_lock(path):
    """Pin an ancestor against delete/rename while using Windows' path-based unlink."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80, 0x3, None, 3, 0x02200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        st = path.lstat()
        if _link(st) or not stat.S_ISDIR(st.st_mode):
            raise ValueError("不能通过目录链接清理文件。")
        yield
    finally:
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)


@contextmanager
def _leaf(parent, *, create=False):
    """Resolve each ancestor without following symlinks. All handles close on error."""
    if not parent.is_absolute() or ".." in parent.parts:
        raise ValueError("清理目录必须为绝对路径。")
    with ExitStack() as stack:
        if os.name == "nt":
            # Lock the validated chain downwards (sharing reads/writes, not DELETE).
            for directory in reversed((parent, *parent.parents)):
                if create and directory != Path(parent.anchor):
                    directory.mkdir(mode=0o700, exist_ok=True)
                stack.enter_context(_windows_directory_lock(directory))
            yield None
        else:
            flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
            fd = os.open(parent.anchor, flags)
            stack.callback(os.close, fd)
            for component in parent.parts[1:]:
                if create:
                    try:
                        os.mkdir(component, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                fd = os.open(component, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            yield fd


def _remove_entries(entries, *, scan_only=False):
    """Preflight EVERY candidate before any unlink. Recheck identity before deleting."""
    entries = list(dict.fromkeys(entries))
    plan = []
    for path in entries:
        try:
            with _leaf(path.parent) as fd:
                st = os.stat(path if fd is None else path.name, dir_fd=fd, follow_symlinks=False)
                if _link(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise ValueError("拒绝清理链接、目录或非普通文件：" + path.name)
                plan.append((path, st.st_dev, st.st_ino, st.st_size))
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError) as exc:
            raise ValueError("无法安全访问清理路径：" + path.name) from exc
    if not scan_only:
        for path, device, inode, size in plan:
            with _leaf(path.parent) as fd:
                name = path if fd is None else path.name
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (_link(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                        or (st.st_dev, st.st_ino, st.st_size) != (device, inode, size)):
                    raise ValueError("文件在检查期间发生变化；停止清理。")
                os.unlink(name, dir_fd=fd)
    return {"deletedFiles": len(plan), "freedBytes": sum(row[3] for row in plan)}


def cleanup_weights(root, manifest, variant, residual_only=False, protected=(), scan_only=False):
    root = Path(root)
    if not root.is_absolute() or root == Path(root.anchor) or ".." in root.parts:
        raise ValueError("清理操作需要专用权重目录。")
    if any(_overlaps(root, output) for output in protected):
        raise ValueError("权重目录与作品目录重叠，已阻止清理。")
    identifier = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,239}")
    seen, files = set(), []
    for spec in variant["files"]:
        parts = spec["driveRelativePath"].split("/")
        if (len(parts) < 3 or parts[:2] != [manifest["id"], variant["id"]]
                or parts[-1] != spec["filename"]
                or any(not identifier.fullmatch(p) or p.endswith(".") or
                       p.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL",
                            *(f"COM{i}" for i in range(1,10)), *(f"LPT{i}" for i in range(1,10))}
                       for p in parts)
                or spec["filename"].lower().endswith((".part", ".tmp", ".aria2"))):
            raise ValueError("权重文件不属于当前模型版本的清单目录。")
        path = root.joinpath(*parts)
        key = str(path).casefold()
        if key in seen:
            raise ValueError("权重清单包含重复的文件。")
        seen.add(key)
        if not residual_only:
            files.append(path)
        files.extend(path.with_name(path.name + ext) for ext in (".part", ".tmp", ".aria2"))
    if not seen:
        raise ValueError("不能清理空权重清单。")
    return _remove_entries(files, scan_only=scan_only)


def cleanup_config_temps(state_dir, output_dir):
    # These names are generated exclusively by ConfigStore; no recursion and no gallery temp files.
    state = Path(state_dir)
    if state == Path(state.anchor) or state.resolve().is_relative_to(Path(output_dir).expanduser().resolve()):
        raise ValueError("状态目录不能是作品目录。")
    if not state.exists():
        return {"deletedFiles": 0, "freedBytes": 0}
    with _leaf(state):
        entries = [path for path in state.iterdir() if re.fullmatch(r"\.config-[a-z0-9_]{8}\.tmp", path.name)]
    return _remove_entries(entries)
