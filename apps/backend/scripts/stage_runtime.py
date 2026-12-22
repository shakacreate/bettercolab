"""Stage only allowlisted, digest-verified x64 release tools and app-local MSVC."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import urllib.request
import zipfile

scripts = Path(__file__).resolve().parent
cache = Path(os.getenv("BETTERCOLAB_BUILD_CACHE", scripts.parent / "build" / "runtime-cache"))
out = Path(sys.argv[1]) / "runtime"
cache.mkdir(exist_ok=True, parents=True)
out.mkdir(exist_ok=True, parents=True)
allow = {"llamas": {"llama-completion.exe", "llama-completion-impl.dll", "llama-common.dll", "llama.dll",
                    "mtmd.dll", "libomp.dll", "ggml.dll", "ggml-base.dll", "LICENSE-LLVM-OpenMP"},
         "openssh": {"ssh.exe", "ssh-keygen.exe", "libcrypto.dll"},
         "ffmpegs": {"ffmpeg.exe"}}
expected = set()
for item in json.loads((scripts / "runtime-lock.json").read_text()):
    key = item["id"]
    archive = cache / (key + (".zip" if key in allow else ".txt"))
    if not archive.exists():
        urllib.request.urlretrieve(item["url"], archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != item["sha256"]:
        raise ValueError("Unexpected build dependency digest: " + key)
    if key not in allow:
        shutil.copyfile(archive, out / archive.name)
        expected.add(archive.name)
        continue
    with zipfile.ZipFile(archive) as z:
        for entry in z.namelist():
            name = Path(entry).name
            if name == "LICENSE.txt":
                name = key + "-LICENSE.txt"
            elif not (name in allow[key] or (key == "llamas" and name.startswith("ggml-cpu-") and name.endswith(".dll"))
                      or (key == "ffmpegs" and "/bin/" in entry and name.endswith(".dll"))):
                continue
            if name in expected:
                raise ValueError("Duplicate runtime entry: " + name)
            expected.add(name)
            (out / name).write_bytes(z.read(entry))
    if not allow[key].issubset(expected):
        raise ValueError("Incomplete runtime: " + key)

roots = [Path(os.environ[k]) for k in ("ProgramFiles(x86)", "ProgramFiles") if k in os.environ]
crts = sorted(p for root in roots for p in root.glob("Microsoft Visual Studio/*/*/VC/Redist/MSVC/*/x64/Microsoft.VC14*.CRT"))
if not crts:
    raise RuntimeError("MSVC x64 redistributables needed on the build machine")
for file in crts[-1].glob("*.dll"):
    shutil.copyfile(file, out / file.name)
    expected.add(file.name)
if set(p.name for p in out.iterdir()) != expected:
    raise RuntimeError("Unexpected files in generated runtime directory; please use a fresh build tree")
print("Staged", len(expected), "runtime files.")
