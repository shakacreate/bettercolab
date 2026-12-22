"""Python control messages executed only in the provider's Colab worker kernel."""
from __future__ import annotations

from .native_worker import SOURCE

_MEMORY = """
import os, subprocess, time, json
from pathlib import Path

def _vram_mib():
    output = subprocess.check_output(['nvidia-smi','--query-gpu=memory.used',
                                      '--format=csv,noheader,nounits'], text=True)
    return int(output.splitlines()[0].strip())
"""


def start(root, session, manifest, variant, models_root, port, *, panel_drive=False, t4_trial=False):
    native = manifest["pinnedEnv"]["engine"] != "comfyui"
    source = SOURCE if native else ""
    files = [f["driveRelativePath"] for f in variant["files"]]
    payload = {
        "weights": root + "/runs/" + session + "/weights",
        "output": root + "/runs/" + session + "/output",
        "port": port, "engine": manifest["pinnedEnv"]["engine"],
        "model": manifest["id"], "precision": variant["quantization"],
    }
    return _MEMORY + f"""
import socket
def _launch():
    root = Path({root!r})
    cfg = {payload!r}
    run = root / 'runs' / {session!r}
    py = root / 'venv' / 'bin' / 'python'
    repo = root / 'engine'
    if not py.is_file() or not repo.is_dir():
        raise FileNotFoundError('pinned runtime missing')
    with socket.socket() as s:
        # The just-verified loopback probe may still have a TIME_WAIT socket.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(('127.0.0.1', cfg['port']))
        except OSError as exc:
            import errno
            if exc.errno != errno.EADDRINUSE:
                raise
            print('BC_PORT_BUSY', flush=True)
            return
    folder = Path(cfg['output'])
    if {panel_drive!r}:
        storage=Path('/content/drive/MyDrive/BetterColab/outputs/ComfyUI')
        if not os.path.ismount('/content/drive') or storage.resolve()!=storage:
            raise RuntimeError("Drive output unavailable")
        dest=storage/{session!r}
        dest.mkdir(parents=True,exist_ok=False)
        run.mkdir(parents=True,exist_ok=False)
        folder.symlink_to(dest,target_is_directory=True)
    else:
        folder.mkdir(parents=True, exist_ok=False)
    if {native!r}:
        weights = Path(cfg['weights'])
        weights.mkdir()
        storage = Path({str(models_root)!r})
        for path in {files!r}:
            src = storage / path
            if not src.is_file() or not src.resolve().is_relative_to(storage.resolve()):
                raise ValueError('invalid weight path')
            parts = Path(path).parts
            prefix = ({manifest["id"]!r}, {variant["id"]!r})
            rel = parts[2:] if parts[:2] == prefix else parts
            if not rel or '..' in rel or Path(path).is_absolute():
                raise ValueError('invalid native weight relative path')
            local = weights.joinpath(*rel)
            local.parent.mkdir(parents=True,exist_ok=True)
            local.symlink_to(src)
        (run / 'native.py').write_text({source!r},encoding='utf-8')
        (run / 'config.json').write_text(json.dumps(cfg),encoding='utf-8')
        args = [str(py),str(run / 'native.py'),str(run / 'config.json')]
    else:
        args = [str(py),'main.py','--listen','127.0.0.1','--port',str(cfg['port']),
                '--output-directory',str(folder),'--disable-auto-launch']
        if {t4_trial!r}:
            args.extend(['--disable-dynamic-vram','--lowvram','--cpu-vae','--disable-pinned-memory'])
    baseline = _vram_mib()
    with (run / 'engine.log').open('ab') as log:
        proc = subprocess.Popen(args, cwd=repo, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                env=dict(os.environ, BETTERCOLAB_RUN={session!r},
                                         HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1'))
    (run / 'pid').write_text(str(proc.pid))
    print('BC_START',proc.pid,baseline,flush=True)
_launch()
"""


def alive(pid):
    return f"""
from pathlib import Path
def _check():
    try:
        return Path('/proc/{pid}/stat').read_text().split(') ')[-1].split()[0] not in ('Z','X')
    except FileNotFoundError:
        return False
print('BC_ALIVE',int(_check()),flush=True)
"""


def tail_log(root, session, lines=25):
    """读取远端引擎日志末尾若干行，辅助定位启动失败原因。"""
    return f"""
from pathlib import Path
def _tail():
    log_path = Path({root!r}) / 'runs' / {session!r} / 'engine.log'
    if log_path.is_file():
        rows = log_path.read_text(encoding='utf-8', errors='replace').splitlines()
        print('\\n'.join(rows[-{int(lines)}:]), flush=True)
_tail()
"""


def stop(pid, session, baseline):
    # Use both session nonce and process group ownership to avoid killing a reused PID.
    return _MEMORY + f"""
import signal
def _shutdown():
    pid, baseline = {pid!r}, {baseline!r}
    who = b'BETTERCOLAB_RUN=' + {session.encode()!r}
    def own():
        try:
            env = Path('/proc',str(pid),'environ').read_bytes()
            return who in env.split(bytes([0])) and os.getpgid(pid) == pid
        except (FileNotFoundError, ProcessLookupError):
            return False
    for sig, seconds in ((signal.SIGTERM, 6), (signal.SIGKILL, 3)):
        if not own():
            break
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            break
        until = time.monotonic()+seconds
        while own() and time.monotonic() < until:
            time.sleep(0.15)
    for i in range(24):
        used = _vram_mib()
        if not own() and used <= baseline + 64:
            print('BC_STOP',used,flush=True)
            return
        time.sleep(0.35)
    raise RuntimeError('unable to verify VRAM release')
_shutdown()
"""


def backup(source, output, destination):
    return f"""
from pathlib import Path
import hashlib, os, shutil
def _backup():
    src, dest = Path({source!r}), Path({destination!r})
    out = Path({output!r})
    drive = Path('/content/drive')
    if not os.path.ismount(drive) or not (drive/'MyDrive').is_dir():
        raise RuntimeError('Drive is not mounted')
    if (not src.is_file() or not src.resolve().is_relative_to(out.resolve())
            or not dest.resolve().is_relative_to(drive/'MyDrive'/'BetterColab'/'outputs')):
        raise ValueError('invalid output or backup path')
    dest.parent.mkdir(parents=True,exist_ok=True)
    tmp = dest.with_name(dest.name + '.part')
    if dest.exists():
        raise FileExistsError('refusing to replace existing output')
    with tmp.open('xb') as target:
        try:
            digest = hashlib.sha256()
            with src.open('rb') as stream:
                for block in iter(lambda:stream.read(1<<20),b''):
                    target.write(block)
                    digest.update(block)
            target.flush()
            os.fsync(target.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        size = src.stat().st_size
        if not size or tmp.stat().st_size != size:
            raise RuntimeError('backup size mismatch')
        actual = hashlib.sha256()
        with tmp.open('rb') as saved:
            for block in iter(lambda:saved.read(1<<20),b''):
                actual.update(block)
        if actual.digest()!=digest.digest():
            raise RuntimeError('backup checksum mismatch')
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    print('BC_BACKUP',size,flush=True)
_backup()
"""


def probe(pid):
    return alive(pid) + """
import urllib.request
try:
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            'http://127.0.0.1:8188/system_stats', timeout=5) as response:
        print('BC_HTTP',response.status)
except OSError:
    print('BC_BUSY')
"""
