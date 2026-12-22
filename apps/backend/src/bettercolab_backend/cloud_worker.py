"""Standalone worker sent over an existing private kernel or SSH stdin."""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path


class Failure(Exception):
    pass


def directory(path):
    if path.is_symlink():
        raise Failure("PATH")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def verified(path, spec):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != spec["sizeBytes"]:
        return False
    with path.open("rb") as src:
        digest = hashlib.sha256()
        for chunk in iter(lambda: src.read(8 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == spec["sha256"]


def stage(target, spec, fetch):
    if verified(target, spec):
        return True
    if target.is_symlink() or target.exists():
        raise Failure("CORRUPT")
    if shutil.disk_usage(target.parent).free < spec["sizeBytes"] + (3 << 30):
        raise Failure("SPACE")
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        part = Path(work) / "transfer.part"
        fetch(part)
        if not verified(part, spec):
            raise Failure("HASH")
        if target.exists() or target.is_symlink():
            raise Failure("CONFLICT")
        part.rename(target)
    return False


def download(url, target, size):
    with urllib.request.urlopen(url, timeout=100) as source, target.open("xb") as out:
        if not source.geturl().startswith("https://"):
            raise Failure("URL")
        for data in iter(lambda: source.read(8 << 20), b""):
            if out.tell() + len(data) > size:
                raise Failure("HASH")
            out.write(data)


def remote_copy(src, dst):
    if not shutil.which("rclone"):
        raise Failure("RCLONE")
    result = subprocess.run(["rclone", "copyto", str(src), str(dst), "--immutable", "--checksum",
                             "--multi-thread-streams", "4", "--retries", "2", "--ask-password=false"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, timeout=3600)
    if result.returncode:
        raise Failure("STORAGE")


def weight(job, cache):
    spec = job["spec"]
    name = spec["filename"]
    target = cache / name
    url = "https://huggingface.co/{source}/resolve/{revision}/{filename}".format(**spec)
    def hf(path):
        download(url, path, spec["sizeBytes"])

    if job.get("fast"):
        return target, stage(target, spec, hf)
    remote = job["remote"]
    seed = job["seed"]
    if remote:
        obj = remote + "/BetterColab/models/gguf/" + name
        hit = stage(target, spec, hf if seed else lambda p: remote_copy(obj, p))
        if seed:
            remote_copy(target, obj)
    else:
        folder = directory(Path(job["root"]) / "gguf")
        durable = folder / name
        if seed and not durable.exists():
            stage(durable, spec, hf)
        if not durable.is_file() or durable.is_symlink() or durable.stat().st_size != spec["sizeBytes"]:
            raise Failure("MISSING")
        hit = stage(target, spec, lambda p: shutil.copyfile(durable, p))
    return target, hit


def runtime(archives, cache, work, binary="llama-completion"):
    # Extract only verified releases, never run from an editable cloud-drive folder.
    for spec in archives:
        archive = cache / spec["url"].split("/")[-1]
        stage(archive, spec, lambda p: download(spec["url"], p, spec["sizeBytes"]))
        with tarfile.open(archive, "r:gz") as tar:
            for item in tar:
                name = Path(item.name).name
                if not (name == binary or re.fullmatch(r"lib[\w.-]+\.so(?:\.[\d.]+)?", name)):
                    continue
                target = work / name
                if item.isfile():
                    with tar.extractfile(item) as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst, 4 << 20)
                elif item.issym() or item.islnk():
                    link = Path(item.linkname).name
                    if not re.fullmatch(r"lib[\w.-]+\.so(?:\.[\d.]+)?", link):
                        raise Failure("BINARY")
                    target.symlink_to(link)
    exe = work / binary
    if not exe.is_file() or exe.is_symlink():
        raise Failure("BINARY")
    exe.chmod(0o700)
    return exe


def generate(job, model, cache):
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        work = Path(temp)
        exe = runtime(job["archives"], cache, work)
        source = work / "prompt.txt"
        source.write_text(job["prompt"], encoding="utf-8")
        env = dict(os.environ, LD_LIBRARY_PATH=str(work) + ":" + os.environ.get("LD_LIBRARY_PATH", ""))
        result = subprocess.run([str(exe), "-m", str(model), "-f", str(source), "--offline",
                                 "--conversation", "--jinja", "--single-turn", "--no-display-prompt",
                                 "--no-escape", "--simple-io", "-ngl", "auto", "-c", "4096", "-n", "1024"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=900, cwd=work, env=env)
        text = result.stdout.decode("utf-8", "replace").strip().removesuffix("[end of text]").strip()
        text = text.split("</think>")[-1].split("<|channel|>final<|message|>")[-1].strip()
        if result.returncode or not text:
            raise Failure("ENGINE")
        return text[:16000]


def launch_panel(job, model, cache):
    import time, socket, urllib.error
    with socket.socket() as check:
        check.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        check.bind(("127.0.0.1",8188))
    work = Path(tempfile.mkdtemp(prefix="chat-",dir=cache))
    exe = runtime(job["archives"],cache,work,"llama-server")
    env = dict(os.environ,LD_LIBRARY_PATH=str(work)+":"+os.environ.get("LD_LIBRARY_PATH",""),
               BETTERCOLAB_CHAT=job["panel"])
    proc = subprocess.Popen([str(exe),"-m",str(model),"--host","127.0.0.1","--port","8188",
                             "--offline","--slots","--webui","--jinja","-ngl","auto","-c","8192"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                            start_new_session=True, cwd=work, env=env)
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        for _ in range(240):
            if proc.poll() is not None:
                break
            try:
                with local.open("http://127.0.0.1:8188/health", timeout=2) as response:
                    if response.status==200 and proc.poll() is None:
                        return str(proc.pid)
            except OSError:
                pass
            time.sleep(1)
        raise Failure("ENGINE")
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
        raise


def main(job):
    import fcntl
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise Failure("HOST")
    if job["colab"] and (not os.path.ismount("/content/drive") or
                          not Path("/content/drive/MyDrive").is_dir()):
        raise Failure("DRIVE")
    # The VM's private local disk is ephemeral. Never treat it as the durable store.
    cache = directory(Path("/content" if job["colab"] else "/tmp") / ("bettercolab-gguf-" + str(os.getuid())))
    if cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o077:
        raise Failure("PATH")
    with os.fdopen(os.open(cache / "worker.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure("BUSY")
        if not job["colab"]:
            job["root"] = str(Path.home() / "BetterColab" / "models")
        model, hit = weight(job, cache)
        answer = launch_panel(job,model,cache) if job.get("panel") else (
            generate(job, model, cache) if job["prompt"] else "")
        return {"text": answer, "cacheHit": hit}


def entry(job):
    os.umask(0o077)
    try:
        response = main(job)
    except Failure as exc:
        response = {"error": str(exc)}
    except subprocess.TimeoutExpired:
        response = {"error": "TIMEOUT"}
    except Exception:
        response = {"error": "IO"}
    print("BC_CLOUD " + json.dumps(response, ensure_ascii=True), flush=True)
