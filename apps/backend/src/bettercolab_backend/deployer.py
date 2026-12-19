"""Gate and pinned installation primitives for the six-stage service pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from shlex import quote
from textwrap import dedent
from urllib.parse import urlsplit

from packaging.requirements import Requirement

from .models import VerifyReport
from .recipe_manager import _atom, _validate_pins, is_safe_model_id

DRIVE = "/content/drive/MyDrive"
MODELS = DRIVE + "/BetterColab/models"
_ROLES = {"checkpoint": "checkpoints", "diffusion_model": "diffusion_models",
          "text_encoder": "text_encoders", "vae": "vae", "audio_codec": "audio_encoders",
          "lora": "loras", "config": "configs"}


class GateError(RuntimeError):
    def __init__(self, report: dict):
        self.report = report
        super().__init__(report.get("blockReason", "Manifest Gate rejected model"))


def engine_root(manifest: dict, variant: dict) -> str:
    if not is_safe_model_id(manifest["id"]) or not _atom(variant["id"]):
        raise ValueError("invalid engine path")
    return f"/content/BetterColab/{manifest['id']}/{variant['id']}"


def _drive_root(path) -> str:
    root = PurePosixPath(path)
    if (not root.is_relative_to(DRIVE) or ".." in root.parts
            or any(char in str(root) for char in "\n\r\0\\")):
        raise ValueError("a mounted MyDrive directory is required")
    return root.as_posix()


_MOUNT_CHECK = """
import os
if not os.path.ismount('/content/drive') or not os.path.isdir('/content/drive/MyDrive'):
    raise RuntimeError("Drive is no longer mounted")
"""

# Git transport normally requires a full SHA even for a short object ID listed
# in a manifest. Resolve the abbreviation without ever checking out a branch.
_RESOLVER = r"""
import ipaddress, json, re, socket, sys, urllib.request, urllib.parse
repo, pin = sys.argv[1:]
url = urllib.parse.urlsplit(repo)
for addr in socket.getaddrinfo(url.hostname, 443, type=socket.SOCK_STREAM):
    if not ipaddress.ip_address(addr[4][0]).is_global:
        raise ValueError("non-public Git host")
if len(pin) < 40:
    if url.hostname != 'github.com' or not re.fullmatch(r'/[\w.-]+/[\w.-]+', url.path):
        raise ValueError("use a full commit SHA outside GitHub")
    endpoint = 'https://api.github.com/repos' + url.path.removesuffix('.git') + '/commits/' + pin
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            raise ValueError('redirect resolving Git pin')
    with urllib.request.build_opener(NoRedirect).open(endpoint, timeout=30) as response:
        full = json.load(response)['sha']
    if not re.fullmatch('[a-f0-9]{40}', full) or not full.startswith(pin):
        raise ValueError("unresolved or mismatched commit")
    pin = full
print(pin)
"""


def _checkout(repo, pin, destination):
    parts = urlsplit(repo)
    if parts.query or parts.fragment or parts.port not in (None, 443) or not re.fullmatch(
            r"https://[A-Za-z0-9.-]+(?::443)?/[A-Za-z0-9./_~-]+", repo):
        raise ValueError("HTTPS repository URL required")
    pin = pin.lower()
    return [
        f"echo 'Resolving locked commit {pin}'",
        f"full=$(python3 -I - {quote(repo)} {pin} <<'BC_RESOLVE'",
        _RESOLVER.strip(), "BC_RESOLVE", ")",
        "(",
        f'  git init -q -- "{destination}"',
        f'  cd "{destination}"',
        f'  git -c http.followRedirects=false fetch -q --no-tags --depth=1 {quote(repo)} "$full"',
        f"  git checkout --detach {pin}",
        '  test "$(git rev-parse --verify HEAD)" = "$full"',
        ")",
    ]


def build_install_script(manifest: dict, variant: dict, models_dir=MODELS) -> str:
    """Generate a fully pinned bash script; no branch or dependency resolution fallback."""
    root = PurePosixPath(engine_root(manifest, variant))
    env = manifest["pinnedEnv"]
    _validate_pins(env)
    drive = PurePosixPath(_drive_root(models_dir))
    stamp = hashlib.sha256(json.dumps([env, variant, str(drive)], sort_keys=True).encode()).hexdigest()
    commands = [
        "set -euo pipefail", "umask 077", "unset PYTHONPATH PYTHONHOME", "export GIT_TERMINAL_PROMPT=0",
        "export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null PIP_CONFIG_FILE=/dev/null",
        f"root={quote(str(root))}",
        'mkdir -p "$(dirname "$root")"',
        # 仅复用本实例已原子发布、锁定信息一致且依赖自检通过的环境。
        f'pin={stamp}',
        'live=$(readlink "$root" || true)',
        'if [[ "$live" == "$root".release.???????? && -d "$live/engine" && -x "$live/venv/bin/python" '
        '&& "$(cat "$live/.bc-pin" 2>/dev/null || true)" == "$pin" ]] && '
        'python3 -I -m pip --python="$live/venv/bin/python" check --isolated --disable-pip-version-check; then',
        '  echo BC_ENV_REUSED',
        '  exit 0',
        'fi',
        # Virtual environments cannot be relocated safely. Commit both engine
        # and interpreter with one atomic symlink exchange only after success.
        'stage=$(mktemp -d "$root.release.XXXXXXXX")',
        'trap \'if [ "$(readlink "$root" || true)" != "$stage" ]; then rm -rf -- "$stage"; fi\' EXIT',
        *_checkout(env["repoUrl"], env["engineCommit"], "$stage/engine"),
    ]
    for node in env.get("customNodes", []):
        commands.extend([
            'test ! -L "$stage/engine/custom_nodes"',
            'mkdir -p "$stage/engine/custom_nodes"',
            f'test ! -e "$stage/engine/custom_nodes/{node["name"]}"',
            f'test ! -L "$stage/engine/custom_nodes/{node["name"]}"',
            *_checkout(node["repoUrl"], node["commit"], "$stage/engine/custom_nodes/" + node["name"]),
        ])
    commands.append('python3 -I -m venv --without-pip "$stage/venv"')
    commands.extend([
        'pip_cache=/tmp/bettercolab-pip-cache',
        'mkdir -p "$pip_cache"',
    ])
    packages: dict[str, list[str]] = {}
    for package in env["pythonPackages"]:
        requirement = Requirement(package)
        version = next(iter(requirement.specifier)).version
        cuda = re.search(r"\+(cu[0-9]+)$", version)
        index = "https://pypi.org/simple"
        if cuda and requirement.name.lower() in {"torch", "torchvision", "torchaudio"}:
            index = "https://download.pytorch.org/whl/" + cuda.group(1)
        packages.setdefault(index, []).append(quote(f"{requirement.name}=={version}"))
    for index, pins in packages.items():
        pin_args = " ".join(pins)
        commands.extend([
            '_bc_uv_ok=0',
            'if command -v uv >/dev/null 2>&1; then',
            '  echo "Detected uv, installing pinned wheels via local SSD cache..."',
            '  mkdir -p /tmp/bettercolab-uv-cache',
            '  set +e',
            f'  uv pip install --no-config --python="$stage/venv/bin/python" --no-deps --only-binary=:all: --cache-dir=/tmp/bettercolab-uv-cache --index-url={index} {pin_args}',
            '  _bc_uv_rc=$?',
            '  set -e',
            '  if [ "$_bc_uv_rc" -eq 0 ]; then',
            '    _bc_uv_ok=1',
            '  else',
            '    echo "uv install unavailable or failed, falling back to local SSD pip..."',
            '  fi',
            'fi',
            'if [ "$_bc_uv_ok" -ne 1 ]; then',
            '  python3 -I -m pip --python="$stage/venv/bin/python" install --isolated --no-deps --only-binary=:all: '
            f'--disable-pip-version-check --progress-bar=off --cache-dir="$pip_cache" --index-url={index} {pin_args}',
            'fi',
        ])
    commands.append('python3 -I -m pip --python="$stage/venv/bin/python" check --isolated --disable-pip-version-check')
    if env["engine"] == "comfyui":
        commands.extend(['test ! -L "$stage/engine/models"', 'mkdir -p "$stage/engine/models"'])
        for entry in variant["files"]:
            role = _ROLES[entry["role"]]
            parts = entry["driveRelativePath"].split("/")
            if any(not _atom(part) for part in parts) or parts[-1] != entry["filename"]:
                raise ValueError("invalid weight link")
            weight = quote(str(drive.joinpath(*parts)))
            folder = f"$stage/engine/models/{role}"
            commands.extend([
                f'test ! -L "{folder}"',
                f'mkdir -p "{folder}"',
                f'test -f {weight}',
                f'ln -sT -- {weight} "{folder}/{entry["filename"]}"',
            ])
    commands.extend([
        'echo "$pin" > "$stage/.bc-pin"',
        'previous=$(readlink "$root" || true)',
        'ln -sT -- "$stage" "$stage/live"',
        'mv -Tf -- "$stage/live" "$root"',
        "trap - EXIT",
        # Only reclaim one of this installer's own exact sibling paths.
        'if [[ "$previous" == "$root".release.???????? && "$previous" != "$stage" '
        '&& "$(dirname "$previous")" == "$(dirname "$root")" ]]; then',
        '  rm -rf -- "$previous"', "fi",
    ])
    return "\n".join(commands) + "\n"


def _program(kind: str, folder, manifest: dict, variant: dict, complete: int = 0, *, residual_only=False, protected=()):
    # Deliberately transmit only the IDs and the files relevant to this scan.
    # Python literals carry manifest inputs as data, never as shell fragments.
    payload = {"folder": _drive_root(folder), "manifest": {"id": manifest["id"]},
               "variant": {"id": variant["id"], "files": variant["files"]}, "complete": complete}
    body = _MOUNT_CHECK + "\nimport json\n" + Path(__file__).with_name("weight_verifier.py").read_text("utf-8")
    if kind == "verify":
        body += (
            "\nprint(json.dumps(verify_weights(PAYLOAD['folder'], PAYLOAD['manifest'], PAYLOAD['variant'], "
            "on_progress=lambda ev: print(json.dumps(ev), flush=True))))\n"
        )
    elif kind == "uninstall":
        root = PurePosixPath(payload["folder"])
        outputs = PurePosixPath(DRIVE) / "BetterColab" / "outputs"
        if root == PurePosixPath(DRIVE) or outputs.is_relative_to(root) or root.is_relative_to(outputs):
            raise ValueError("Drive 清理目录必须与成品目录分离，不能是 MyDrive 根目录。")
        payload.update(residual_only=residual_only, protected=[str(outputs), *protected])
        body += "\n" + Path(__file__).with_name("cleanup.py").read_text("utf-8")
        body += """
result = cleanup_weights(PAYLOAD["folder"], PAYLOAD["manifest"], PAYLOAD["variant"],
                         PAYLOAD["residual_only"], PAYLOAD["protected"])
print(json.dumps(result))
"""
    elif kind == "download":
        body += "\n" + Path(__file__).with_name("downloader.py").read_text("utf-8")
        body += """
download_weights(PAYLOAD['folder'], PAYLOAD['manifest'], PAYLOAD['variant'],
                 lambda event: print(json.dumps(event), flush=True), complete=PAYLOAD['complete'])
"""
    else:
        raise ValueError("invalid remote program")
    return (f"# bettercolab:{kind}\nPAYLOAD = {payload!r}\n"
            f"exec({body!r}, {{'PAYLOAD': PAYLOAD, '__package__': None}})\n")


def _installer(script):
    # The official kernel runs Python. Child stdout/stderr must explicitly be
    # relayed through the kernel stream rather than inherited by the host VM.
    return "# bettercolab:install\n" + _MOUNT_CHECK + f"\nCOMMAND = {script!r}\n" + dedent("""
        import subprocess, tempfile
        with tempfile.TemporaryFile(mode='w+t') as script:
            script.write(COMMAND)
            script.seek(0)
            with subprocess.Popen(['bash', '-s'], stdin=script, text=True, errors='replace',
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
                for line in proc.stdout:
                    print(line, end='', flush=True)
                if proc.wait():
                    raise RuntimeError("pinned environment installation failed")
    """)


def _verdict(raw, manifest, variant, folder):
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("empty verification output")
    report = VerifyReport.model_validate_json(lines[-1]).model_dump(exclude_none=True)
    files = variant["files"]
    if (report["modelId"] != manifest["id"] or report["variantId"] != variant["id"]
            or not files or report["totalCount"] != len(files) or len(report["files"]) != len(files)):
        raise RuntimeError("malformed verification report")
    count = 0
    for item, spec in zip(report["files"], files, strict=True):
        expected = spec["sizeBytes"]
        if (item["fileId"] != spec["id"] or item["filename"] != spec["filename"]
                or item["expectedBytes"] != expected or item["actualBytes"] < 0
                or item["drivePath"] != str(PurePosixPath(folder) / spec["driveRelativePath"])):
            raise RuntimeError("verification report does not match manifest")
        if item["status"] == "verified":
            if item["actualBytes"] != expected or item.get("hasPartFile", False):
                raise RuntimeError("inconsistent verified state")
            count += 1
    if (report["verifiedCount"] != count or report["passed"] != (count == len(files))
            or report["missingBytes"] < 0 or (report["passed"] and report["missingBytes"])):
        raise RuntimeError("invalid verification aggregate")
    return report


class Deployer:
    """Only scans runtime storage; no local path is ever used for model downloads."""
    def __init__(self, runtime, hub, *, models_dir=MODELS):
        self.runtime = runtime
        self.hub = hub
        self.models_dir = models_dir
        self.phase = "IDLE"
        self._lock = asyncio.Lock()

    async def _scan(self, manifest, variant, folder, *, broadcast=True):
        self.phase = "VERIFYING"

        async def on_verify_line(line):
            text = line.strip()
            if not text:
                return
            try:
                ev = json.loads(text)
            except ValueError:
                return
            if isinstance(ev, dict) and ev.get("event") == "verify.progress":
                idx = ev.get("index", 0)
                total = ev.get("total", 0)
                filename = ev.get("filename", "")
                mode = ev.get("mode", "")
                status = ev.get("status", "")
                if status == "hashing":
                    pct = float(ev.get("percent", 0.0))
                    done_gb = float(ev.get("bytesDone", 0)) / (1024 ** 3)
                    total_gb = float(ev.get("bytesTotal", 0)) / (1024 ** 3)
                    await self.hub.log(
                        "INFO",
                        "verify",
                        f"正在校验第 {idx}/{total} 项（全量哈希 {pct:.0f}% · {done_gb:.1f}/{total_gb:.1f} GB）：{filename}",
                    )
                    return
                mode_label = "快速凭证" if mode == "fast" else ("全量哈希" if mode == "full" else "元信息")
                status_label = "通过" if status == "verified" else f"异常({status})"
                await self.hub.log(
                    "INFO",
                    "verify",
                    f"正在校验第 {idx}/{total} 项（{mode_label}）：{filename} -> {status_label}",
                )

        try:
            await self.hub.log("INFO", "verify", f"正在校验 {manifest['id']} ({variant['id']}) 的 Drive 权重…")
            raw = await self.runtime.provider.run(
                _program("verify", folder, manifest, variant),
                timeout=1800,
                on_line=on_verify_line,
            )
            result = _verdict(raw, manifest, variant, folder)
            await self.hub.log("INFO", "verify", f"已完成 {manifest['id']} ({variant['id']}) 校验：{result['verifiedCount']}/{result['totalCount']} 通过")
            self.phase = "VERIFIED" if result["passed"] else "BLOCKED"
            if broadcast:
                await self.hub.publish("verify.result", result)
            return result
        except BaseException:
            self.phase = "BLOCKED"
            raise

    async def verify(self, manifest: dict, variant: dict):
        async with self._lock:
            return await self._scan(manifest, variant, self.models_dir)

    async def uninstall(self, manifest, variant, residual_only, protected=()):
        async with self._lock:
            code = _program("uninstall", self.models_dir, manifest, variant,
                            residual_only=residual_only, protected=protected)
            raw = await self.runtime.provider.run(code, timeout=7200)
            result = json.loads(raw.strip())
            if (not isinstance(result, dict) or set(result) != {"deletedFiles", "freedBytes"}
                    or any(type(n) is not int or n < 0 for n in result.values())):
                raise RuntimeError("未收到可验证的 Drive 清理结果，请重新校验。")
            return result

    async def require_verified(self, manifest: dict, variant: dict):
        report = await self.verify(manifest, variant)
        if not report["passed"]:
            raise GateError(report)
        return report

    async def download(self, manifest: dict, variant: dict, resume=False):
        async with self._lock:
            folder = self.models_dir
            before = await self._scan(manifest, variant, folder, broadcast=False)
            jobs, complete = [], 0
            for entry, check in zip(variant["files"], before["files"], strict=True):
                if check["status"] != "verified":
                    jobs.append(entry)
                else:
                    complete += entry["sizeBytes"]

            started_files: set[str] = set()
            done_files: set[str] = set()

            async def progress(line):
                if line.strip():
                    data = json.loads(line)
                    if data["modelId"] != manifest["id"] or data["variantId"] != variant["id"]:
                        raise RuntimeError("unexpected download progress")
                    name = data.get("currentFile", "")
                    overall = float(data.get("overallPercent", 0.0))
                    file_pct = float(data.get("filePercent", 0.0))
                    if name and name not in started_files:
                        started_files.add(name)
                        await self.hub.log("INFO", "download", f"正在下载文件 {name}（总进度 {overall:.1f}%）")
                    if name and file_pct >= 100 and name not in done_files:
                        done_files.add(name)
                        await self.hub.log("INFO", "download", f"已完成文件 {name}（总进度 {overall:.1f}%）")
                    await self.hub.publish("download.progress", data)

            self.phase = "DOWNLOADING"
            try:
                operation = "断点续传" if resume else "下载"
                await self.hub.log("INFO", "download", f"{operation} {len(jobs)} 个未校验通过的文件。")
                if jobs:
                    work = {"id": variant["id"], "files": jobs}
                    code = _program("download", folder, manifest, work, complete)
                    await self.runtime.provider.run(code, timeout=24 * 3600, on_line=progress)
            except asyncio.CancelledError:
                # A cancelled runtime cannot be trusted. Never mark it verified.
                self.phase = "BLOCKED"
                raise
            except Exception as exc:
                await self.hub.log("ERROR", "download", f"下载未完成 ({type(exc).__name__})，正在重新校验。")
            # Mandatory even if every item was already present or transfer failed.
            return await self._scan(manifest, variant, folder)

    async def install(self, manifest: dict, variant: dict, *, skip_pre_scan: bool = False):
        async with self._lock:
            folder = self.models_dir
            if not skip_pre_scan:
                report = await self._scan(manifest, variant, folder)
                if not report["passed"]:
                    raise GateError(report)
            self.phase = "DEPLOYING"

            reused = False

            async def log(line):
                nonlocal reused
                if line.strip() == "BC_ENV_REUSED":
                    reused = True
                    await self.hub.log("INFO", "deploy", "当前实例锁定环境自检通过，已跳过重装。")
                    return
                if line.strip():
                    await self.hub.log("INFO", "deploy", line)

            try:
                code = _installer(build_install_script(manifest, variant, folder))
                await self.runtime.provider.run(code, timeout=7200, on_line=log)
                self.phase = "INSTALLED"
                return reused
            except BaseException:
                self.phase = "BLOCKED"
                raise
