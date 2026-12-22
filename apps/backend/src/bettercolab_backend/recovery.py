"""崩溃后的只读观察。只恢复已提交的任务，绝不申请、认领或释放实例。"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import uuid4
from types import SimpleNamespace

from .models import GenerationJob
from .provider import ColabProvider, Runtime, _expires_in, _origin, _safe_id


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _account(auth):
    tokens = auth._tokens or {}
    identity = tokens.get("subject") or tokens.get("email")
    if not identity or not tokens.get("bound"):
        raise ValueError("请重新绑定原账号。")
    return _hash(identity.encode())


def _host(state, endpoint, name):
    raw_alias = "bettercolab-" + _safe_id(endpoint)
    # 新版按 OpenSSH 的小写别名写入，已有记录仍接受原始拼写。
    alias = raw_alias if name.startswith(raw_alias + "-") else raw_alias.lower()
    if not re.fullmatch(re.escape(alias) + r"-[0-9a-f]{16}\.known_hosts", name):
        raise ValueError("主机记录不匹配。")
    folder = state / "ssh"
    path = folder / name
    if folder.resolve() != state.resolve() / "ssh" or path.is_symlink():
        raise ValueError("主机记录路径异常。")
    data = path.read_bytes()
    fields = data.decode("ascii").split()
    if len(fields) != 3 or fields[0] != alias or fields[1] not in (
            "ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa"):
        raise ValueError("缺少受信任的主机公钥。")
    return (alias, path), _hash(data)


def remember(engine, job, ticket):
    from .inference_engine import _TunnelAdapter

    adapter = getattr(engine, "_adapter", None)
    if not isinstance(adapter, _TunnelAdapter) or adapter.transport is not None:
        return None
    provider = adapter.runtime.provider
    endpoint = provider._owned_endpoint
    if not endpoint or provider._current().endpoint != endpoint:
        raise ValueError("缺少本次申请的确认记录。")
    from .config import work_dirs
    if not provider._known_identity:
        raise ValueError("缺少主机身份。")
    host = provider._known_identity[1]
    state = host.parent.parent
    if host.parent.name != "ssh" or state not in work_dirs(provider.state_dir):
        raise ValueError("临时主机记录不可用于跨进程恢复。")
    name = host.name
    _, pin = _host(state, endpoint, name)
    data = {"account": _account(provider.auth), "endpoint": endpoint, "host": name,
            "pin": pin, "ticket": ticket, "job": job.model_dump(mode="json", exclude_none=True)}
    data["vm_worker"] = bool(getattr(adapter, "vm_job", None))
    data["session"] = getattr(adapter, "session", "")
    data["backup"] = bool(getattr(job, "_backup_requested", False))
    # 仅写入用户状态目录，保存单条活动任务配方，不保存授权或 SSH 密钥。
    path = state / "active-comfy.json"
    if path.is_symlink() or (path.exists() and json.loads(path.read_bytes())["job"]["id"] != job.id):
        raise RuntimeError("尚有上次任务待核对，未提交。")
    tmp = state / (uuid4().hex + ".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        if json.loads(path.read_bytes()) != data:
            raise OSError("恢复记录读回失败。")
    finally:
        tmp.unlink(missing_ok=True)
    return path


class Observer(ColabProvider):
    async def disconnect(self):
        raise RuntimeError("只读观察不能释放实例。")

    async def _google(self, method, path, **kwargs):
        if (method, path) != ("GET", "/tun/m/assignments"):
            raise RuntimeError("只读观察不允许更改实例。")
        return await super()._google(method, path, **kwargs)


async def recover(service, path):
    from .inference_engine import ComfyUIAdapter, NativePythonAdapter, RemoteJobFailed
    from . import delivery, ssh_transport

    jobs, auth = service.jobs, service.auth
    observer = adapter = job = None
    try:
        if path.is_symlink() or path.stat().st_size > 4 << 20:
            raise ValueError
        record = json.loads(path.read_bytes())
        if record["account"] != _account(auth):
            raise ValueError
        ticket = record["ticket"]
        job_data = GenerationJob.model_validate(record["job"])
        if not re.fullmatch("[a-zA-Z0-9_-]{1,160}", ticket) or not re.fullmatch("[a-f0-9]{32}", job_data.id):
            raise ValueError
        manifest, variant = service.recipes.variant(job_data.modelId, job_data.variantId)
        native = manifest["pinnedEnv"]["engine"] != "comfyui"
        directory = service._settings()["localOutputDir"]
        if any(i.id == job_data.id for i in service.gallery()):
            path.unlink(missing_ok=True)
            jobs.recovery = "上次成品已在本地，请在 Colab 管理会话中核对计费。"
            return
        state = getattr(service.config, "state_dir", path.parent)
        observer = Observer(auth, state, proxy_setting=lambda: service.config.get().networkProxyUrl)
        rows = (await observer._google("GET", "/tun/m/assignments"))["assignments"]
        if rows == []:
            jobs.recovery = "原实例已不在账号列表中，未重提任务。请核对画廊与备份。"
            return
        if len(rows) != 1 or rows[0]["endpoint"] != record["endpoint"]:
            raise ValueError
        row = rows[0]
        endpoint = _safe_id(row["endpoint"])
        identity, pin = _host(path.parent, endpoint, record["host"])
        if pin != record["pin"] or not (state / "ssh" / "identity_ed25519").is_file():
            raise ValueError
        info = row["runtimeProxyInfo"]
        observer._known_identity = identity
        algo = identity[1].read_text("ascii").split()[1]
        observer._known_host_key_algos = ssh_transport._ssh_host_key_algorithms(algo, [])
        observer._runtime = Runtime(endpoint, _origin(info["url"]), info["token"],
                                    row.get("accelerator", ""), "AUTO", _expires_in(info))
        adapter_type = NativePythonAdapter if native else ComfyUIAdapter
        adapter = adapter_type(SimpleNamespace(provider=observer, hub=jobs.hub), service.config)
        adapter.output = "/output"
        if record.get("vm_worker"):
            from .deployer import engine_root
            from .cloud_jobs import ticket as canonical_ticket
            if (native or not re.fullmatch("[a-f0-9]{32}", record["session"])
                    or ticket != canonical_ticket(job_data.id)):
                raise ValueError
            adapter.output = engine_root(manifest, variant) + "/runs/" + record["session"] + "/output"
            adapter.vm_job = job_data
        else:
            await adapter._reopen_tunnel(resume_read=True)
        if ticket == job_data.id and not job_data.remoteId and record.get("backup"):
            ticket = (await delivery.read_live(adapter, job_data))["ticket"]
        job_data.remoteId = ticket
        adapter.client_id = job_data.id
        saved_artifact = None
        history = {} if adapter.vm_job else await adapter._get("/history/" + ticket)
        if not adapter.vm_job and ticket not in history:
            queue = await adapter._get("/queue")
            if not any(entry[1] == ticket for entry in queue["queue_running"] + queue["queue_pending"]):
                if ticket not in await adapter._get("/history/" + ticket):
                    if not record.get("backup"):
                        raise ValueError
                    receipt = await delivery.read_live(adapter, job_data, ticket, attempts=1)
                    if receipt["state"] != "saved":
                        raise ValueError
                    from pathlib import PurePosixPath
                    from .gallery_manager import Artifact
                    source = PurePosixPath(receipt["source"])
                    if source.is_absolute() or ".." in source.parts or "\\" in str(source):
                        raise ValueError
                    saved_artifact = Artifact(source.name, str(PurePosixPath(adapter.output) / source))
        if record["account"] != _account(auth):
            raise ValueError
        job = job_data
        jobs.jobs[job.id] = job
        job.status, job.stepLabel = "running", "只读跟踪原任务"
        jobs.recovery = "正在只读跟踪上次生成，完成后将取回本地。原实例仍可能计费，请勿重新连卡。"
        await jobs._notify()

        async def progress(percent, label, eta=None):
            job.progress, job.stepLabel = percent, label
            await jobs.hub.publish("job.progress", {"jobId": job.id, "progress": percent, "stepLabel": label})

        if saved_artifact is None:
            adapter._ticket[ticket] = job.outputType
            artifact = await adapter.wait_result(ticket, progress)
        else:
            artifact = saved_artifact
        if record["account"] != _account(auth):
            raise ValueError
        job.status = "downloading_result"
        await progress(95, "取回上次成品")
        if adapter.vm_job:
            await adapter._reopen_tunnel(resume_read=True)
        elif record.get("backup") and job.cloudState:
            await delivery.confirm(adapter, job, ticket, jobs.hub)
        item = await service._gallery.save(adapter, artifact, job, manifest, directory, False, jobs.hub)
        job.status, job.progress, job.stepLabel = "completed", 100, "已取回本地"
        jobs.recovery = "已取回上次成品，请核对本地与 Drive 保存状态。原实例可能仍在计费，请在 Colab 管理会话中核对并释放。"
        path.unlink(missing_ok=True)
        await jobs.hub.publish("job.completed", {"jobId": job.id, "localOutputPath": item.localPath})
    except Exception as exc:
        if isinstance(exc, RemoteJobFailed):
            path.unlink(missing_ok=True)
            jobs.recovery = "原任务已在远端失败，请核对 Colab 计费。"
        else:
            jobs.recovery = "未能确认原任务或取回成品。请核对原账号和 Colab 计费，重新绑定后可重试。"
        if job and job.status != "completed":
            job.status = "failed" if isinstance(exc, RemoteJobFailed) else "unconfirmed"
            job.errorMessage = jobs.recovery
        await jobs.hub.log("WARN", "jobs", jobs.recovery)
    finally:
        if adapter:
            await adapter.aclose()
        if observer:
            await observer._close_forward()
            if observer._owns_http:
                await observer._http.aclose()
        await jobs._notify()
