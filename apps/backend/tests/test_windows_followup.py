"""Offline checks of the actual Contents request and generated kernel cancel script."""
import asyncio
import base64
import contextlib
import io
import json
import time
import urllib.request
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from bettercolab_backend import cloud_jobs
from bettercolab_backend.auth import ProviderError
from bettercolab_backend.provider import ColabProvider, Runtime
from test_140_remote_easy import make_adapter, make_job


@pytest.mark.parametrize("mode", ["text", "base64", "invalid", "changed"])
def test_contents_receipt_bound_to_original_instance(tmp_path, mode):
    async def scenario():
        job = make_job()
        output = make_adapter(job).output
        data = {"job": job.id, "state": "running"}

        def respond(request):
            assert request.method == "GET"
            assert request.url.path == f"/api/contents{output}/bc-{job.id}.json"
            assert request.headers["X-Colab-Runtime-Proxy-Token"] == "fixture"
            if mode == "changed":
                provider._generation += 1
            if mode == "invalid":
                return httpx.Response(200, json={"content": None})
            raw = json.dumps(data)
            if mode == "base64":
                raw = base64.encodebytes(raw.encode()).decode()
            return httpx.Response(200, json={"format": mode, "content": raw})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            provider = ColabProvider(SimpleNamespace(), tmp_path, client=client)
            provider._runtime = Runtime("fixture", "https://fixture.invalid", "fixture",
                                        "T4", "T4", time.time() + 1800)
            if mode in ("changed", "invalid"):
                with pytest.raises(ProviderError if mode == "changed" else ValueError):
                    await provider.read_job_receipt(output, job.id)
            else:
                assert await provider.read_job_receipt(output, job.id) == data
            with pytest.raises(ValueError):
                await provider.read_job_receipt(output + "/..", job.id)
    asyncio.run(scenario())


@pytest.mark.parametrize("states, posts", [
    (["pending", None, None], ["/queue"]),
    (["running", None], ["/interrupt"]),
    (["pending", "running", None], ["/queue", "/interrupt"]),
    ([None], []),
])
def test_cancel_does_not_interrupt_unrelated_work(monkeypatch, states, posts):
    job = make_job()
    key = cloud_jobs.ticket(job.id)
    adapter = make_adapter(job)
    positions = iter(states)
    sent = []

    def request(req, timeout):
        if isinstance(req, str):
            assert req == "http://127.0.0.1:8188/queue"
            state = next(positions)
            q = {"queue_running": [[0, "unrelated"]], "queue_pending": []}
            if state:
                q["queue_" + state].append([1, key])
            return io.BytesIO(json.dumps(q).encode())
        sent.append(req.selector)
        assert json.loads(req.data) == ({"delete": [key]} if req.selector == "/queue"
                                      else {"prompt_id": key})
        return io.BytesIO()

    async def run(script, timeout):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exec(script, {})
        return out.getvalue()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=request))
    adapter.runtime.provider.run = run
    if posts:
        asyncio.run(cloud_jobs.cancel(adapter, key))
    else:
        with pytest.raises(RuntimeError, match="尚未确认"):
            asyncio.run(cloud_jobs.cancel(adapter, key))
    assert sent == posts


def test_missing_dispatch_ack_never_submits_again():
    job = make_job()
    job._backup_requested = True
    adapter = make_adapter(job)
    adapter.runtime.provider.run = AsyncMock(side_effect=TimeoutError)
    actual = asyncio.run(cloud_jobs.dispatch(adapter, job, {}))
    assert actual == cloud_jobs.ticket(job.id)
    adapter.runtime.provider.run.assert_awaited_once()
