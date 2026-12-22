"""Robust process-local configuration with atomic persistence."""

from __future__ import annotations

import os
import sys
import secrets
from pathlib import Path
from threading import RLock

from .models import AppConfig, AppConfigPatch


def exclusive_temp(folder: Path, prefix: str, suffix: str):
    """One exclusive create. Windows may report W_OK even when writes are denied."""
    # NamedTemporaryFile can interpret access denied as a filename collision and
    # spin TMP_MAX times. Never unlink a file we did not successfully create.
    path = folder / f"{prefix}{secrets.token_hex(4)}{suffix}"
    return open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))


def resolve_shared(root: Path | str | None = None) -> Path:
    if root is not None:
        directory = Path(root)
        candidates = (directory / "shared", directory)
    else:
        frozen = getattr(sys, "_MEIPASS", None)
        candidates = (
            *((Path(frozen) / "shared",) if frozen else ()),
            *(parent / "shared" for parent in Path(__file__).resolve().parents),
            # Editable/source-wheel invocation must stay inside the checked-out project.
            *(parent / "shared" for parent in (Path.cwd(), *Path.cwd().parents)
              if (parent / "docs" / "BACKEND_SPEC.md").is_file()),
        )
    for candidate in candidates:
        if (candidate / "schemas" / "openapi.yaml").is_file():
            return candidate.resolve()
    raise RuntimeError("BetterColab contract files are missing; expected shared/schemas/openapi.yaml")


def work_dirs(state):
    """Separate operational metadata from user preferences and credentials."""
    state = Path(state)
    if os.name == "nt" and state == Path.home() / ".bettercolab":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        if local.is_absolute():
            yield local / "BetterColab" / "State"
        from .gallery_manager import desktop_exports
        legacy = desktop_exports(state)
        if legacy:
            yield legacy.parent / "State"
    yield state


def io_path(path):
    """Use Win32 extended paths before a generated filename or trash path exceeds MAX_PATH."""
    path = Path(path).expanduser()
    if os.name == "nt" and path.is_absolute() and len(str(path)) >= 105 and len(path.drive) == 2:
        return Path("\\\\?\\" + os.path.normpath(str(path)))
    return path


def display_path(path):
    value = str(path)
    if os.name == "nt" and value.startswith("\\\\?\\") and value[5:7] == ":\\":
        return value[4:]
    return value


def probe_dir(folder):
    folder = io_path(folder)
    phase = "创建目录"
    try:
        folder.mkdir(mode=0o700, exist_ok=True, parents=True)
        if folder.is_symlink() or folder.resolve() != folder.absolute():
            raise ValueError("目录链接")
        phase = "创建临时目录"
        stage = folder / (".bc-check-" + secrets.token_hex(8))
        stage.mkdir(mode=0o700)
        part, final = stage / "part", stage / "final"
        try:
            phase = "写入"
            with part.open("xb") as f:
                f.write(b"BC")
                f.flush()
                os.fsync(f.fileno())
            phase = "改名"
            part.rename(final)
            phase = "读回"
            if final.read_bytes() != b"BC":
                raise OSError("readback")
            phase = "清理"
        finally:
            part.unlink(missing_ok=True)
            final.unlink(missing_ok=True)
            stage.rmdir()
    except (OSError, ValueError) as e:
        return f"{phase} · {type(e).__name__} {getattr(e,'winerror',None) or getattr(e,'errno','')}"


class ConfigStore:
    def __init__(self, state_dir: Path | str, defaults: AppConfig | None = None) -> None:
        self.state_dir = Path(state_dir).expanduser()
        self.path = self.state_dir / "config.json"
        for folder in work_dirs(self.state_dir):
            preference = folder / "preferences.json"
            if (folder != self.state_dir and preference.is_file() and not preference.is_symlink()
                    and folder.resolve() == folder.absolute() and
                    (not self.path.exists() or preference.stat().st_mtime_ns > self.path.stat().st_mtime_ns)):
                self.path = preference
        self._lock = RLock()
        self._defaults = defaults or AppConfig(
            driveModelsRoot="/content/drive/MyDrive/BetterColab/models",
            localOutputDir=str(Path.home() / "Videos" / "BetterColab"),
            backupToDrive=False,
            defaultModelId="wan-2.1",
            defaultVariantId="1.3b-bf16",
            preferredGpuTier="AUTO",
            idleTimeoutMinutes=30,
            onboardingCompleted=False,
        )
        try:
            self._current = AppConfig.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            self._current = self._defaults.model_copy(deep=True)
        self._validate_settings(self._current)

    def get(self) -> AppConfig:
        with self._lock:
            return self._current.model_copy(deep=True)

    @staticmethod
    def _validate_settings(value: AppConfig) -> None:
        from .network import proxy_url
        proxy_url(value.networkProxyUrl)
        if value.idleTimeoutMinutes < 1:
            raise ValueError("idleTimeoutMinutes must be positive")
        if (not value.localOutputDir.strip() or "\x00" in value.localOutputDir
                or not Path(value.localOutputDir).expanduser().is_absolute()):
            raise ValueError("localOutputDir must be an absolute path")
        root = value.driveModelsRoot.rstrip("/")
        prefix = "/content/drive/MyDrive"
        components = root.split("/")[1:]
        if (
            not (root == prefix or root.startswith(prefix + "/"))
            or any(not part or part in {".", ".."} or "\\" in part for part in components)
            or any(ord(char) < 32 or ord(char) == 127 for char in root)
        ):
            raise ValueError("driveModelsRoot must be a safe absolute path inside /content/drive/MyDrive")

    def patch(self, changes: AppConfigPatch) -> AppConfig:
        with self._lock:
            candidate = AppConfig.model_validate(
                self._current.model_dump() | changes.model_dump(exclude_unset=True)
            )
            self._validate_settings(candidate)
            paths = [self.path] + [folder / "preferences.json" for folder in work_dirs(self.state_dir)
                                   if folder != self.state_dir and folder != self.path.parent]
            for i, path in enumerate(paths):
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if path.is_symlink() or path.parent.resolve() != path.parent.absolute():
                        raise PermissionError("配置路径不能为外部链接。")
                    name = None
                    try:
                        with exclusive_temp(path.parent, ".config-", ".tmp") as handle:
                            name = handle.name
                            handle.write(candidate.model_dump_json(indent=2).encode("utf-8"))
                            handle.flush()
                            os.fsync(handle.fileno())
                        os.replace(name, path)
                    finally:
                        if name is not None:
                            Path(name).unlink(missing_ok=True)
                    self.path = path
                    break
                except OSError:
                    if i == len(paths) - 1:
                        raise
            self._current = candidate
            return candidate.model_copy(deep=True)

    def reset(self) -> AppConfig:
        """Reset preferences atomically without moving or forgetting the user's artwork folder."""
        from .cleanup import _leaf, _link, _overlaps
        import stat
        with self._lock:
            if _overlaps(self.path, Path(self._current.localOutputDir).expanduser()):
                raise ValueError("配置文件与作品目录重叠，已阻止重置。")
            with _leaf(self.path.parent, create=True):
                try:
                    st = self.path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if _link(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                        raise ValueError("配置文件不是应用内的普通文件。")
                patch = self._defaults.model_dump() | {"localOutputDir": self._current.localOutputDir}
                return self.patch(AppConfigPatch.model_validate(patch))
