"""Robust process-local configuration with atomic persistence."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from threading import RLock

from .models import AppConfig, AppConfigPatch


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


class ConfigStore:
    def __init__(self, state_dir: Path | str, defaults: AppConfig | None = None) -> None:
        self.state_dir = Path(state_dir).expanduser()
        self.path = self.state_dir / "config.json"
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
            self.state_dir.mkdir(parents=True, exist_ok=True)
            name: str | None = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.state_dir, prefix=".config-", suffix=".tmp", delete=False) as handle:
                    name = handle.name
                    handle.write(candidate.model_dump_json(indent=2).encode("utf-8"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(name, self.path)
            finally:
                if name is not None:
                    Path(name).unlink(missing_ok=True)
            self._current = candidate
            return candidate.model_copy(deep=True)

    def reset(self) -> AppConfig:
        """Reset preferences atomically without moving or forgetting the user's artwork folder."""
        from .cleanup import _leaf, _link, _overlaps
        import stat
        with self._lock:
            if _overlaps(self.path, Path(self._current.localOutputDir).expanduser()):
                raise ValueError("配置文件与作品目录重叠，已阻止重置。")
            with _leaf(self.state_dir, create=True):
                try:
                    st = self.path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if _link(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                        raise ValueError("配置文件不是应用内的普通文件。")
                patch = self._defaults.model_dump() | {"localOutputDir": self._current.localOutputDir}
                return self.patch(AppConfigPatch.model_validate(patch))
