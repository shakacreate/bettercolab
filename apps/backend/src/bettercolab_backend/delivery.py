"""Arm and read a job-scoped VM observer. No request in this module can submit inference."""
import asyncio
import json
from pathlib import Path, PurePosixPath
import re

import httpx

from .gallery_manager import EXTENSIONS
from .recipe_manager import is_safe_model_id
from .recovery import _account


def launch(cfg):
    worker = Path(__file__).with_name("output_worker.py").read_text("utf8")
    return f"""
def _arm():
    import sys, json, os, time, subprocess
    from pathlib import Path
    cfg = {cfg!r}
    output = Path(cfg['root'])
    if not output.is_dir() or output.is_symlink() or output.parent.is_symlink():
        raise ValueError('invalid session output')
    cfg['root'] = str(output.resolve())
    script = output.parent / ('observer-' + cfg['job'] + '.py')
    with script.open('x', encoding='utf8') as f:
        f.write({worker!r})
    receipt = output / ('bc-' + cfg['job'] + '.json')
    child = subprocess.Popen([sys.executable, str(script), json.dumps(cfg)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True)
    for _ in range(100):
        if child.poll() is not None:
            break
        if receipt.is_file() and json.loads(receipt.read_bytes())['job'] == cfg['job']:
            print('BC_ARMED', flush=True)
            return
        time.sleep(0.1)
    raise RuntimeError('observer not ready')
_arm()
"""


async def arm(adapter, job):
    cfg = dict(root=adapter.output, job=job.id, model=job.modelId,
               account=_account(adapter.runtime.provider.auth),
               extensions=sorted(EXTENSIONS[job.outputType]))
    if not is_safe_model_id(job.modelId) or not re.fullmatch("[a-f0-9]{32}", job.id):
        raise ValueError("非法任务标识。")
    reply = await adapter.runtime.provider.run(launch(cfg), timeout=40)
    if "BC_ARMED" not in reply.splitlines():
        raise RuntimeError("未确认云端保存进程已就绪，尚未提交。")


def validate(row, job, account, ticket=None):
    if (not account or row.get("account") != account or row.get("model") != job.modelId
            or row.get("job") != job.id or (ticket and row.get("ticket") != ticket)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", row.get("ticket", ""))):
        raise ValueError("云端回执归属或任务不匹配。")
    if row["state"] == "saved":
        suffix = PurePosixPath(row["path"]).suffix
        expected = f"/content/drive/MyDrive/BetterColab/outputs/{job.modelId}/BC_{job.id}{suffix}"
        if (row["path"] != expected or suffix not in EXTENSIONS[job.outputType]
                or type(row["size"]) is not int or row["size"] < 1
                or not re.fullmatch("[a-f0-9]{64}", row["sha256"])):
            raise ValueError("云端回执校验不通过。")
        job.driveBackupPath = expected
        job.outputSha256, job.outputBytes = row["sha256"], row["size"]
        job.cloudState = "saved"
    return row


async def read_live(adapter, job, ticket=None, *, attempts=10):
    account = _account(adapter.runtime.provider.auth)
    for index in range(attempts):
        adapter.check_session()
        try:
            response = await adapter.http.get("/view", params={"filename": f"bc-{job.id}.json",
                                               "type": "output"}, timeout=6)
            row = response.raise_for_status().json()
            if row.get("ticket"):
                validate(row, job, account, ticket)
                if not ticket or row["state"] in ("saved", "unsaved", "failed", "unknown"):
                    return row
        except httpx.TransportError:
            if index == attempts - 1:
                raise
            if index in (1, 5):
                await adapter._reopen_tunnel(force=True, resume_read=True)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404 or index == attempts - 1:
                raise
        await asyncio.sleep(min(4, 1 + index))
    raise TimeoutError("保存回执待确认。")


async def confirm(adapter, job, ticket, hub):
    try:
        async with asyncio.timeout(180):
            row = await read_live(adapter, job, ticket, attempts=48)
        if row["state"] != "saved":
            job.cloudState = "failed" if row["state"] == "unsaved" else "unknown"
            await hub.log("WARN", "gallery", f"Drive 保存未确认（{row.get('error','unknown')} {row.get('code')}），优先取回本地。")
    except Exception as exc:
        job.cloudState = "unknown"
        await hub.log("WARN", "gallery", f"Drive 回执待核对（{type(exc).__name__}），尝试取回本地。")
    adapter.check_session()


async def read_drive(provider, job):
    if not is_safe_model_id(job.modelId) or not re.fullmatch("[a-f0-9]{32}", job.id):
        raise ValueError("非法任务标识。")
    account = _account(provider.auth)
    path = f"/content/drive/MyDrive/BetterColab/outputs/{job.modelId}/{job.id}.json"
    raw = await provider.run(f"""
import os
from pathlib import Path
p = Path({path!r})
if not os.path.ismount('/content/drive') or p.resolve() != p or p.stat().st_size > 8192:
    raise ValueError('receipt unavailable')
print(p.read_text('utf8'))
""", timeout=30)
    if account != _account(provider.auth):
        raise ValueError("账号已变化。")
    row = validate(json.loads(raw), job, account, job.remoteId)
    if row["state"] != "saved":
        raise RuntimeError("云端保存尚未确认，请核对原任务。")
