"""Offline regression for Easy VM-side ComfyUI dispatch and recovery receipts."""
import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from bettercolab_backend import cloud_jobs, output_worker
from bettercolab_backend.gallery_manager import Artifact
from bettercolab_backend.inference_engine import ComfyUIAdapter, RemoteJobFailed, SubmissionUnconfirmed
from bettercolab_backend.models import GenerationJob
from bettercolab_backend.recipe_manager import RecipeManager
from bettercolab_backend.workflows import _built_in, compile_graph


def make_job():
    return GenerationJob(id=uuid4().hex, modelId="wan-2.1", variantId="1.3b-bf16",
                         taskId="t2v", outputType="video", params={"resolution":"832x480",
                         "durationSec":3,"steps":15,"seed":3,"prompt":"fixture"},
                         createdAt="now", progress=0, status="running")


def make_adapter(job):
    provider = SimpleNamespace(auth=SimpleNamespace(_tokens={"subject":"fixture","bound":True}),
        _generation=5, _owned_endpoint="vm", forward_alive=lambda port:True)
    runtime = SimpleNamespace(provider=provider,_generation=8)
    a = ComfyUIAdapter(runtime,None)
    a.output="/content/BetterColab/wan-2.1/1.3b-bf16/runs/"+uuid4().hex+"/output"
    a.manifest={"id":"wan-2.1"};a.variant={"id":"1.3b-bf16"}
    a.client_id=job.id;a.vm_job=job
    return a


class Handler(BaseHTTPRequestHandler):
    outcome="invalid"
    posts=[]
    def log_message(self,*args):pass
    def do_POST(self):
        data=json.loads(self.rfile.read(int(self.headers["content-length"])))
        type(self).posts.append(data)
        if type(self).outcome=="invalid":
            payload=json.dumps({"error":{"type":"prompt_outputs_failed_validation"},
                "node_errors":{"10":{"class_type":"SaveVideo","errors":[
                {"type":"required_input_missing","extra_info":{"input_name":"format.codec"}}]}}}).encode()
            code=400
        elif type(self).outcome=="429":
            payload=b'{}';code=429
            self.send_response(code);self.send_header("Retry-After","30")
            self.send_header("Content-Length",str(len(payload)))
            self.end_headers();self.wfile.write(payload);return
        else:
            payload=json.dumps({"prompt_id":data["prompt_id"]}).encode();code=200
        self.send_response(code);self.send_header("Content-Length",str(len(payload)))
        self.send_header("Content-Type","application/json");self.end_headers();self.wfile.write(payload)


@pytest.mark.parametrize("outcome",["invalid","429","accepted"])
def test_vm_executor_posts_one_canonical_uuid(tmp_path,monkeypatch,outcome):
    Handler.outcome,Handler.posts="invalid" if outcome=="invalid" else outcome,[]
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    monkeypatch.setattr(output_worker,"observe",lambda *args:None)
    cfg={"root":str((tmp_path/"out").resolve()),"job":uuid4().hex,"model":"wan-2.1",
         "account":"fixture","extensions":[".mp4"],"backup":False}
    Path(cfg["root"]).mkdir()
    payload={"client_id":cfg["job"],"prompt_id":cloud_jobs.ticket(cfg["job"]),"prompt":{}}
    try:
        output_worker.execute(cfg,payload,port=server.server_port,drive=tmp_path/"drive")
        with pytest.raises(FileExistsError):
            output_worker.execute(cfg,payload,port=server.server_port,drive=tmp_path/"drive")
        assert len(Handler.posts)==1
        assert Handler.posts[0]["prompt_id"]==cloud_jobs.ticket(cfg["job"])
        assert str(UUID(hex=cfg["job"]))==Handler.posts[0]["prompt_id"]
        if outcome=="invalid":
            row=json.loads((Path(cfg["root"])/("bc-"+cfg["job"]+".json")).read_bytes())
            assert row["state"]=="rejected" and row["input"]=="format.codec"
        if outcome=="429":
            receipt=json.loads((Path(cfg["root"])/("bc-"+cfg["job"]+".json")).read_bytes())
            assert receipt["state"]=="rejected" and receipt["code"]==429
    finally:
        server.shutdown();server.server_close();thread.join(timeout=2)


def test_workflow_uses_current_dynamic_video_codec():
    manifest,variant=RecipeManager().variant("wan-2.1","1.3b-bf16")
    graph=_built_in(manifest["id"],variant,"t2v")
    compiled=compile_graph(graph,variant,{"resolution":"832x480","durationSec":3,
        "steps":15,"seed":3,"prompt":"x"})
    assert compiled["10"]["inputs"]["format"]=="mp4"
    assert compiled["10"]["inputs"]["format.codec"]=="h264"


def test_error_detail_is_safe():
    error=cloud_jobs.error_label({"code":400,"node":"10","kind":"SaveVideo",
        "issue":"required_input_missing","input":"format.codec"})
    assert "400" in error and "SaveVideo" in error and "format.codec" in error
    assert "/Users/private" not in error


def test_jupyter_dispatch_sends_payload_only_to_kernel():
    j=make_job();a=make_adapter(j)
    script=cloud_jobs.launch({"root":a.output,"job":j.id,"model":j.modelId,
        "account":"opaque","extensions":[".mp4"]},
        {"client_id":j.id,"prompt_id":cloud_jobs.ticket(j.id),
         "prompt":{"1":{"inputs":{"prompt":"private"}}}})
    compile(script,"dispatch.py","exec")
    assert "BC_DISPATCHED" in script and "private" in script
    assert "stdin=subprocess.PIPE" in script and "start_new_session=True" in script


def test_adapter_submits_from_vm_without_ssh_or_local_prompt_post(monkeypatch):
    manifest,variant=RecipeManager().variant("wan-2.1","1.3b-bf16")
    j=make_job();j._backup_requested=True
    provider=SimpleNamespace(auth=SimpleNamespace(_tokens={"subject":"fixture","bound":True}),
        _generation=4,_owned_endpoint="vm",forward_alive=lambda port:False,run=AsyncMock(return_value="BC_DISPATCHED"))
    runtime=SimpleNamespace(provider=provider,_generation=4)
    a=ComfyUIAdapter(runtime,None);a.output="/content/BetterColab/wan-2.1/1.3b-bf16/runs/"+uuid4().hex+"/output";a.manifest,a.variant=manifest,variant;a.vm_job=j;a.client_id=j.id
    a.build_request=AsyncMock(return_value={"client_id":j.id,"prompt_id":cloud_jobs.ticket(j.id),"prompt":{}})
    a._get=AsyncMock(side_effect=AssertionError("unexpected SSH probe"))
    a._ensure_engine_link=AsyncMock(side_effect=AssertionError("unexpected SSH"))
    a._post=AsyncMock(side_effect=AssertionError("local ComfyUI POST"))
    ticket=asyncio.run(a.submit_job("t2v",j.params))
    assert ticket==cloud_jobs.ticket(j.id)
    provider.run.assert_awaited_once()
    a._post.assert_not_awaited();a._get.assert_not_awaited();a._ensure_engine_link.assert_not_awaited()
    assert provider.forward_alive(8188) is False


@pytest.mark.parametrize("state",["saved","local_only","rejected","failed","unknown","submitting"])
def test_cloud_receipt_state_binds_job_and_account(state):
    j=make_job();owner="fixture"
    row={"account":owner,"model":j.modelId,"job":j.id,"ticket":cloud_jobs.ticket(j.id),
        "state":state,"size":5,"sha256":"a"*64,"source":"result.mp4",
        "path":f"/content/drive/MyDrive/BetterColab/outputs/{j.modelId}/BC_{j.id}.mp4"}
    if state in ("saved","local_only"):
        artifact=cloud_jobs.accept(row,j,owner,"/vm/output")
        assert artifact==Artifact("result.mp4","/vm/output/result.mp4")
        assert j.cloudState==("saved" if state=="saved" else "off")
    elif state=="rejected":
        row.update(code=400,reason="prompt_outputs_failed_validation",node="10",kind="SaveVideo",
                   issue="required_input_missing",input="format.codec")
        with pytest.raises(RemoteJobFailed,match="format.codec"):cloud_jobs.accept(row,j,owner,"/vm/output")
    elif state=="failed":
        with pytest.raises(RemoteJobFailed):cloud_jobs.accept(row,j,owner,"/vm/output")
    elif state=="unknown":
        with pytest.raises(SubmissionUnconfirmed):cloud_jobs.accept(row,j,owner,"/vm/output")
    else:
        assert cloud_jobs.accept(row,j,owner,"/vm/output") is None
    with pytest.raises(ValueError):cloud_jobs.accept(row,j,"other-account","/vm/output")


def test_remote_receipt_error_does_not_leak_prompt_or_path():
    j=make_job();a=make_adapter(j)
    from bettercolab_backend.recovery import _account
    row={"account":_account(a.runtime.provider.auth),"model":j.modelId,"job":j.id,"ticket":cloud_jobs.ticket(j.id),
         "state":"rejected","code":400,"reason":"prompt_outputs_failed_validation",
         "node":"10","kind":"SaveVideo","issue":"required_input_missing","input":"format.codec",
         "prompt":"secret text","source":"C:\\Users\\other\\private.mp4"}
    async def read(*args):return row
    a.runtime.provider.read_job_receipt=read
    async def run():
        with pytest.raises(RemoteJobFailed) as err:await cloud_jobs.read(a,j)
        assert "format.codec" in str(err.value)
        assert "secret" not in str(err.value) and "private.mp4" not in str(err.value)
    asyncio.run(run())
