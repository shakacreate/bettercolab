"""Load the immutable bundled recipes and local additions; quarantine invalid manifests."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, FormatChecker
from packaging.requirements import InvalidRequirement, Requirement

from .config import resolve_shared

_PIN = re.compile(r"[a-fA-F0-9]{7,40}")
_SHA256 = re.compile(r"[a-fA-F0-9]{64}")
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,239}")
_RESERVED = {".", ".."}
_MODEL_ID = re.compile(r"[a-z0-9][a-z0-9.-]*")


class RecipeError(ValueError):
    pass


class RecipeNotFound(LookupError):
    pass


def _safe_url(value: str) -> None:
    url = urlsplit(value)
    host = url.hostname or ""
    if url.scheme != "https" or not host or url.username is not None or url.password is not None:
        raise RecipeError("recipe URLs require HTTPS without embedded credentials")
    if host.rstrip(".").lower() in {"localhost", "localhost.localdomain"}:
        raise RecipeError("local addresses are not allowed in remote recipe URLs")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return
    if not address.is_global:
        raise RecipeError("non-global addresses are not allowed in remote recipe URLs")


def _atom(value: str) -> bool:
    return _COMPONENT.fullmatch(value) is not None and value not in _RESERVED and not value.endswith(".")


def is_safe_model_id(value: str) -> bool:
    """Accept dotted IDs but never an unsafe local/Drive path component."""
    return _MODEL_ID.fullmatch(value) is not None and _atom(value)


def _unique(rows: Iterable[Mapping[str, Any]], key: str, subject: str) -> None:
    seen: set[str] = set()
    for row in rows:
        value = row[key]
        if value in seen:
            raise RecipeError(f"duplicate {subject}")
        seen.add(value)


def _schema_load(path: Path) -> Draft202012Validator:
    schema = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _validate_pins(pinned: dict[str, Any]) -> None:
    _safe_url(pinned["repoUrl"])
    if not _PIN.fullmatch(pinned["engineCommit"]):
        raise RecipeError("engineCommit must be a hexadecimal Git commit identifier")
    nodes = pinned.get("customNodes", [])
    _unique(nodes, "name", "custom node name")
    for node in nodes:
        _safe_url(node["repoUrl"])
        if not _atom(node["name"]) or not _PIN.fullmatch(node["commit"]):
            raise RecipeError("custom nodes require a safe name and hexadecimal Git commit identifier")
    package_names: set[str] = set()
    for package in pinned["pythonPackages"]:
        try:
            req = Requirement(package)
        except InvalidRequirement as exc:
            raise RecipeError("invalid pythonPackages requirement") from exc
        specs = list(req.specifier)
        if req.url or req.marker or req.extras or len(specs) != 1 or specs[0].operator != "==" or "*" in specs[0].version:
            raise RecipeError("pythonPackages entries require one exact version, without URLs, extras or markers")
        normalized = re.sub(r"[-_.]+", "-", req.name).lower()
        if normalized in package_names:
            raise RecipeError("duplicate pinned Python package")
        package_names.add(normalized)


def _validate_semantics(manifest: dict[str, Any]) -> None:
    if not is_safe_model_id(manifest["id"]):
        raise RecipeError("unsafe model id")
    _validate_pins(manifest["pinnedEnv"])
    _unique(manifest["variants"], "id", "variant id")
    _unique(manifest["tasks"], "id", "task id")
    for task in manifest["tasks"]:
        if not _atom(task["id"]):
            raise RecipeError("unsafe task id")
        _unique(task["inputs"], "key", "task input key")
    for variant in manifest["variants"]:
        if not _atom(variant["id"]):
            raise RecipeError("unsafe variant id")
        files = variant["files"]
        _unique(files, "id", "file id in a variant")
        _unique(files, "driveRelativePath", "Drive path in a variant")
        if variant["totalSizeBytes"] != sum(item["sizeBytes"] for item in files):
            raise RecipeError("totalSizeBytes does not equal the sum of declared files")
        for item in files:
            _safe_url(item["downloadUrl"])
            filename, path = item["filename"], item["driveRelativePath"]
            components = path.split("/")
            if any(not _atom(part) for part in components) or not _atom(filename) or filename != PurePosixPath(path).name:
                raise RecipeError("unsafe or inconsistent model file path")
            if filename.endswith((".part", ".tmp", ".aria2")):
                raise RecipeError("model filename conflicts with incomplete-download suffix")
            digest = item.get("sha256", "")
            if "sha256" in item and not _SHA256.fullmatch(digest):
                raise RecipeError("sha256 must be 64 hexadecimal characters")


def _parse(path: Path) -> Any:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise RecipeError("duplicate JSON property")
            result[key] = value
        return result

    def reject_constant(_: str) -> Any:
        raise RecipeError("non-finite JSON number")

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=reject_duplicates, parse_constant=reject_constant)


class RecipeManager:
    def __init__(
        self,
        contracts_root: Path | str | None = None,
        custom_dir: Path | str | None = None,
        *,
        manifests: Iterable[dict[str, Any]] | None = None,
        catalog_path: Path | str | None = None,
    ) -> None:
        shared = resolve_shared(contracts_root)
        self._schema = _schema_load(shared / "schemas" / "model-manifest.schema.json")
        self._entries: dict[str, dict[str, Any]] = {}
        self.rejected: list[tuple[str, str]] = []
        if manifests is not None and catalog_path is not None:
            raise RecipeError("provide injected manifests or one explicit catalog, not both")
        if manifests is None:
            catalog_file = (
                Path(catalog_path).expanduser() if catalog_path is not None
                else shared / "recipes" / "catalog.v1.json"
            )
            catalog = _parse(catalog_file)
            if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
                raise RecipeError("catalog does not contain a models array")
            for item in catalog["models"]:
                self._try_add(item, catalog_file.name)
            if catalog_path is not None:
                if self.rejected:
                    reasons = "; ".join(f"{label}: {reason}" for label, reason in self.rejected)
                    raise RecipeError(f"explicit catalog rejected: {reasons}")
                if not self._entries:
                    raise RecipeError("explicit catalog has no valid model manifests")
        else:
            for item in manifests:
                self._try_add(item, "injected catalog")
        if custom_dir is not None:
            for path in sorted(Path(custom_dir).glob("*.json")):
                try:
                    item = _parse(path)
                except (OSError, ValueError) as exc:
                    self.rejected.append((path.name, str(exc)))
                else:
                    self._try_add(item, path.name)

    def _try_add(self, item: Any, source: str) -> None:
        model_id = item.get("id") if isinstance(item, dict) else "invalid record"
        try:
            error = next(self._schema.iter_errors(item), None)
            if error:
                path = ".".join(str(part) for part in error.absolute_path) or "<root>"
                raise RecipeError(f"manifest schema mismatch at {path}: {error.validator}")
            _validate_semantics(item)
            if model_id in self._entries:
                raise RecipeError("duplicate manifest id; refusing to override accepted recipe")
        except (RecipeError, ValueError) as exc:
            self.rejected.append((f"{source}:{model_id}", str(exc)))
        else:
            self._entries[model_id] = deepcopy(item)

    def add_task(self, model_id, task):
        tasks = self._entries[model_id]["tasks"]
        if not any(t["id"] == task["id"] for t in tasks):
            tasks.append(deepcopy(task))

    def restore_imports(self, root):
        from .workflow_import import location, read_import
        for manifest in self.list_manifests():
            for variant in manifest["variants"]:
                try:
                    paths = sorted(location(root, manifest, variant).glob("import-*.json"))
                except (OSError, ValueError):
                    continue
                for path in paths:
                    try:
                        task, _ = read_import(root, manifest, variant, path.stem)
                        self.add_task(manifest["id"], task)
                    except (OSError, ValueError, RecursionError):
                        self.rejected.append((path.name, "自定义工作流校验失败"))

    def list_manifests(self) -> list[dict[str, Any]]:
        return deepcopy(list(self._entries.values()))

    def get(self, model_id: str) -> dict[str, Any]:
        try:
            return deepcopy(self._entries[model_id])
        except KeyError as exc:
            raise RecipeNotFound(f"unknown or rejected model: {model_id}") from exc

    def variant(self, model_id: str, variant_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        manifest = self.get(model_id)
        for candidate in manifest["variants"]:
            if candidate["id"] == variant_id:
                return manifest, candidate
        raise RecipeNotFound(f"unknown variant for {model_id}: {variant_id}")
