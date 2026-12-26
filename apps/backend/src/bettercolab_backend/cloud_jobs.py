"""Easy ComfyUI jobs run on the VM. Only receipts cross the network while sampling."""
import asyncio
import json
from pathlib import Path, PurePosixPath
import re
from uuid import UUID

import httpx

from . import delivery
from .gallery_manager import Artifact, EXTENSIONS
from .recipe_manager import is_safe_model_id
from .recovery import _account
from .ssh_transport import retry_seconds


def ticket(key):
    return str(UUID(hex=key))


def launch(cfg, payload):
    # Send input over stdin, never in process arguments or a prompt file.
    source = Path(__file__).with_name("output_worker.py").read_text("utf8")
    message = json.dumps({"cfg": cfg, "payload": payload}, ensure_ascii=False)
    return f"""
def _bc_dispatch():
    import sys, json, subprocess, os, time
    from pathlib import Path
    msg = json.loads({message!r})
    cfg = msg['cfg']
    out = Path(cfg['root'])
    if not out.is_dir() or out.is_symlink() or out.parent.is_symlink():
        raise ValueError('invalid engine run')
    cfg['root'] = str(out.resolve())
    program = out.parent / ('worker-' + cfg['job'] + '.py')
    with program.open('x', encoding='utf8') as f:
        f.write({source!r})
    child = subprocess.Popen([sys.executable, '-I', str(program)], stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    with child.stdin:
        child.stdin.write(json.dumps(msg).encode('utf8'))
    record = out / ('bc-' + cfg['job'] + '.json')
    for _ in range(100):
        if record.is_file():
            print('BC_DISPATCHED', flush=True)
            return
        if child.poll() is not None:
            break
        time.sleep(.1)
    raise RuntimeError('worker start unconfirmed')
_bc_dispatch()
"""


def error_label(row):
    reason = row.get("reason")
    if reason == "invalid_prompt_id":
        return "ComfyUI 拒绝了任务编号，请检查版本兼容性。"
    def tag(key):
        value = row.get(key)
        return value if isinstance(value, str) and re.fullmatch(r"[\w.:%-]{1,70}", value) else ""

    code = row.get("code")
    prefix = f"ComfyUI HTTP {code}" if type(code) is int else "ComfyUI"
    if code == 429:
        return prefix + " · 提交被限流，未自动重发。"
    issue = tag("issue") or tag("reason")
    hint = {"required_input_missing": "缺少必填输入", "value_not_in_list": "参数或模型名不在可用列表",
            "invalid_input_type": "输入类型错误", "bad_linked_input": "节点连线无效",
            "missing_node_type": "缺少工作流节点", "invalid_dynamic_input": "动态参数无效",
            "prompt_outputs_failed_validation": "输出节点校验失败"}.get(issue, issue or "工作流未被接受")
    return " · ".join(x for x in (prefix, "节点 " + tag("node") if tag("node") else "",
                                  tag("kind"), tag("input"), hint) if x)


async def dispatch(adapter, job, data):
    from .inference_engine import SubmissionUnconfirmed
    adapter.check_session()
    if not is_safe_model_id(job.modelId) or not re.fullmatch("[a-f0-9]{32}", job.id):
        raise ValueError("任务标识无效。")
    cfg = dict(root=adapter.output, job=job.id, account=_account(adapter.runtime.provider.auth),
               model=job.modelId, extensions=sorted(EXTENSIONS[job.outputType]),
               backup=bool(job._backup_requested))
    script = launch(cfg, data)
    try:
        reply = await adapter.runtime.provider.run(script, timeout=55)
        if "BC_DISPATCHED" not in reply.splitlines():
            raise RuntimeError("未收到执行回执")
    except Exception as exc:
        # Jupyter may disconnect after the process started. Poll the same id.
        try:
            adapter.check_session()
        except RuntimeError:
            raise SubmissionUnconfirmed("原实例已变化，提交结果待核对。") from exc
        if hasattr(adapter.runtime, "hub"):
            await adapter.runtime.hub.log("WARN", "jobs", "云端启动回执中断，只核对原任务，未重新提交。")
    return ticket(job.id)


def accept(row, job, owner, output):
    from .inference_engine import RemoteJobFailed, SubmissionUnconfirmed
    delivery.validate(row, job, owner, ticket(job.id))
    state = row["state"]
    if state == "rejected":
        raise RemoteJobFailed(error_label(row))
    if state == "failed":
        raise RemoteJobFailed("ComfyUI 已确认原任务执行失败或中止，请查看引擎日志。")
    if state == "unknown":
        raise SubmissionUnconfirmed("云端无法确认原任务，已停止等待。请核对原实例和计费。")
    if state not in ("saved", "local_only", "unsaved"):
        return None
    if (type(row.get("size")) is not int or row["size"] <= 0
            or not re.fullmatch("[a-f0-9]{64}", row.get("sha256", ""))):
        raise ValueError("成品校验信息不完整。")
    path = PurePosixPath(row["source"])
    if (path.is_absolute() or ".." in path.parts or "\\" in str(path) or "\0" in str(path)
            or path.suffix.lower() not in EXTENSIONS[job.outputType]):
        raise ValueError("云端成品路径无效。")
    job.outputBytes, job.outputSha256 = row["size"], row["sha256"]
    job.cloudState = {"saved":"saved", "unsaved":"failed", "local_only":"off"}[state]
    return Artifact(path.name, str(PurePosixPath(output) / path))


async def read(adapter, job):
    adapter.check_session()
    provider = adapter.runtime.provider
    owner = _account(provider.auth)
    try:
        row = await provider.read_job_receipt(adapter.output, job.id)
    except (httpx.HTTPError, OSError, ValueError, TimeoutError) as exc:
        # Only read from the already authenticated loopback if Contents is unavailable.
        adapter.check_session()
        if not adapter.http or not provider.forward_alive(8188):
            raise
        response = await adapter.http.get("/view", params={"type":"output",
                                          "filename":f"bc-{job.id}.json"}, timeout=8)
        row = response.raise_for_status().json()
    adapter.check_session()
    if not isinstance(row, dict):
        raise ValueError("缺少任务回执。")
    return row, accept(row, job, owner, adapter.output)


async def wait(adapter, job, progress):
    from .inference_engine import SubmissionUnconfirmed
    clock = asyncio.get_running_loop().time
    start = clock()
    deadline = start + adapter.TOTAL_SECONDS
    failures = 0
    last = ""
    key = ticket(job.id)
    while True:
        advanced = getattr(adapter, "_last_steps", {}).get(key, start)
        end = min(deadline, advanced + adapter.STALL_SECONDS)
        if clock() >= end:
            raise SubmissionUnconfirmed("原任务已达到等待时限，请核对云端回执和计费。")
        try:
            async with asyncio.timeout_at(end):
                row, artifact = await read(adapter, job)
        except (httpx.HTTPError, TimeoutError, OSError, ValueError, KeyError, TypeError) as exc:
            failures += 1
            delay = min(30, 2 ** failures)
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                delay = max(delay, retry_seconds(exc.response.headers.get("Retry-After","")) or 60)
            if failures > 7 or delay > 120:
                raise SubmissionUnconfirmed("原任务回执暂不可读，请核对原实例和计费。") from None
            if progress:
                await progress(5, f"连接恢复中 · {delay} 秒后只读核对原任务")
            await asyncio.sleep(min(delay, max(0, end - clock())))
            continue
        if artifact:
            return artifact
        stage = row["state"]
        if stage in ("submitting", "checking") and clock() - start > 240:
            raise SubmissionUnconfirmed("云端未确认接单，已阻止重复提交。")
        if progress and (last != stage or failures):
            pct, label = {"saving": (95, "生成完成 · 正在校验成品"),
                          "running": (5, "云端已接单 · 正在生成"),
                          "checking": (4, "核对原任务是否已接单")}.get(stage, (3, "云端正在提交工作流"))
            await progress(pct, label)
        failures, last = 0, stage
        await asyncio.sleep(min(2 if clock()-start < 60 else 5, max(0, end - clock())))


async def cancel(adapter, key):
    if key != ticket(adapter.client_id):
        raise ValueError("任务编号不匹配。")
    adapter.check_session()
    script = f"""
def _cancel_job():
    import urllib.request, json, time
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
    base = 'http://127.0.0.1:8188'
    key = {key!r}
    def position():
        with opener.open(base + '/queue', timeout=5) as r:
            q = json.load(r)
        for state in ('queue_running', 'queue_pending'):
            if any(x[1] == key for x in q[state]):
                return state
        return None
    def post(url, data):
        req = urllib.request.Request(base + url, data=json.dumps(data).encode(),
                                     headers={{'Content-Type':'application/json'}})
        with opener.open(req, timeout=5):
            pass
    state = position()
    if state is None:
        return  # Absence before any action cannot confirm cancellation.
    if state == 'queue_pending':
        post('/queue', {{'delete':[key]}})
        state = position()  # It could have started while the delete was in flight.
    if state == 'queue_running':
        post('/interrupt', {{'prompt_id':key}})
    for _ in range(20):
        if position() is None:
            print('BC_STOPPED',flush=True)
            return
        time.sleep(.5)
_cancel_job()
"""
    reply = await adapter.runtime.provider.run(script, timeout=40)
    adapter.check_session()
    if "BC_STOPPED" not in reply.splitlines():
        raise RuntimeError("尚未确认原任务停止，继续核对状态。")
