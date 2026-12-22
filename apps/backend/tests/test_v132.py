"""Offline release regressions. No external accounts, GPU or credentials required."""
import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

import httpx
import pytest

from bettercolab_backend import auth, cloud, deployer, native_worker, service, profiles, inference_engine as engine
from conftest import CONTRACT_ROOT

COSY = next(m for m in json.loads((CONTRACT_ROOT / "shared/recipes/catalog.v1.json").read_text("utf-8"))["models"]
            if m["id"] == "cosyvoice-2")


def test_cloud_speech_recipe():
    v = COSY["variants"][0]
    service._require_staged_pins(COSY, v)
    engine.InferenceEngine.preflight(None, COSY, v)
    script = deployer.build_install_script(COSY, v)
    assert "Matcha-TTS" in script and "whisper" in script and "pip" in script and script.count("#sha256=") == 2
    assert "zero_shot_prompt.wav" in script
    compile(native_worker.SOURCE, "native.py", "exec")
    assert "inference_zero_shot" in native_worker.SOURCE
    assert COSY["tasks"][0]["id"] == "tts"


def test_cloud_speech_reference(tmp_path):
    task = COSY["tasks"][0]
    data = engine._parameters(task, {"text":"你好"}, "T4")
    adapter = engine.NativePythonAdapter(None, None)
    adapter.manifest = COSY
    assert "referenceWav" not in asyncio.run(adapter.build_request(task, data))["params"]
    with pytest.raises(ValueError):
        engine._parameters(task, {"text":"你好", "referenceText":"你好"}, "T4")
    path = tmp_path / "ref.wav"
    data.update(refAudio=str(path), referenceText="示例")
    for seconds in (2, 3):
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "NONE"))
            wav.writeframes(bytes(32000 * seconds))
        if seconds == 2:
            with pytest.raises(ValueError):
                asyncio.run(adapter.build_request(task, data))
    encoded = asyncio.run(adapter.build_request(task, data))["params"]
    assert "refAudio" not in encoded and base64.b64decode(encoded["referenceWav"]) == path.read_bytes()
    assert "referenceWav" not in data


@pytest.mark.parametrize("fault", ["lost", "timeout", "no_gpu", "read", "changed"])
def test_render_link_before_single_post(fault):
    runtime = SimpleNamespace(provider=SimpleNamespace(forward_alive=lambda port: runtime.online), online=fault != "lost")
    adapter = engine.NativePythonAdapter(runtime, None)
    adapter.manifest = COSY
    def repair(**kwargs):
        runtime.online = True
        if fault == "changed":
            runtime._generation = 2
    adapter._reopen_tunnel = AsyncMock(side_effect=repair)
    states = [{"devices": [] if fault == "no_gpu" else [{"type":"cuda", "vram_total":100}]}]
    if fault in ("timeout", "changed"):
        states.insert(0, httpx.ReadTimeout("fixture"))
    adapter._get = AsyncMock(side_effect=states)
    adapter._post = AsyncMock(return_value=httpx.Response(200, json={"prompt_id":"ok"}))
    if fault == "read":
        adapter._post.side_effect = httpx.ReadError("response lost")
    if fault in ("no_gpu","changed"):
        with pytest.raises(RuntimeError):
            asyncio.run(adapter.submit_job("tts", {}))
        adapter._post.assert_not_awaited()
    elif fault == "read":
        with pytest.raises(engine.SubmissionUnconfirmed):
            asyncio.run(adapter.submit_job("tts", {}))
        adapter._post.assert_awaited_once()
    else:
        assert asyncio.run(adapter.submit_job("tts", {})) == "ok"
        adapter._post.assert_awaited_once()
        adapter._reopen_tunnel.assert_awaited_once_with(force=(fault == "lost"))

def test_wait_result_preserves_live_tunnel(monkeypatch):
    monkeypatch.setattr(engine.asyncio, "sleep", AsyncMock())
    provider = SimpleNamespace(forward_alive=lambda port: True, run=AsyncMock())
    adapter = engine.NativePythonAdapter(SimpleNamespace(provider=provider), None)
    adapter.pid = 42
    adapter._ticket["id"] = "audio"
    adapter._get = AsyncMock(side_effect=[httpx.ReadTimeout("fixture") for _ in range(6)] + [{"id": {"status": {"completed": True}, "outputs": {}}}])
    adapter._reopen_tunnel = AsyncMock()
    adapter._artifact = lambda outputs, kind: "done"
    assert asyncio.run(adapter.wait_result("id", None)) == "done"
    provider.run.assert_not_awaited()
    adapter._reopen_tunnel.assert_not_awaited()

def test_wait_result_repairs_dead_forward(monkeypatch):
    monkeypatch.setattr(engine.asyncio, "sleep", AsyncMock())
    provider = SimpleNamespace(forward_alive=lambda port: False, run=AsyncMock(return_value="BC_ALIVE 1"))
    adapter = engine.NativePythonAdapter(SimpleNamespace(provider=provider), None)
    adapter.pid = 42
    adapter._ticket["id"] = "audio"
    adapter._get = AsyncMock(side_effect=[httpx.ReadTimeout("fixture"), httpx.ReadTimeout("fixture"), {"id": {"status": {"completed": True}, "outputs": {}}}])
    adapter._reopen_tunnel = AsyncMock()
    adapter._artifact = lambda outputs, kind: "done"
    assert asyncio.run(adapter.wait_result("id", None)) == "done"
    assert adapter._reopen_tunnel.await_count == 2
    assert adapter._reopen_tunnel.await_args_list[0].kwargs == {"force": False, "resume_read": True}
    assert adapter._reopen_tunnel.await_args_list[1].kwargs == {"force": True, "resume_read": True}    


@pytest.mark.parametrize("provider", ["runpod","vast","google"])
def test_profiles(monkeypatch, provider):
    db = {}
    p = profiles.Profiles()
    async def vault(key, *args):
        if not args:
            return db.get(key)
        if args[0] is None:
            del db[key]
        else:
            db[key] = args[0]
    monkeypatch.setattr(p, "_vault", vault)
    account = SimpleNamespace(status=AsyncMock(return_value={"authenticated":True}),
                              _store=SimpleNamespace(get=lambda:"fixture-private"),switch_profile=AsyncMock())
    remote = SimpleNamespace(discover=AsyncMock(return_value={"instances":[]}),targets={})
    async def call(action, **kw):
        req = profiles.AccountRequest(action=action, provider=provider, **kw)
        result = await p.process(req, account, remote)
        assert "fixture-private" not in json.dumps(result)
        return result["accounts"]
    for label in ["a","b"]:
        rows = asyncio.run(call("save",label=label,apiKey="fixture-private"))
    assert len(rows)==2
    key = rows[0]["id"]
    asyncio.run(call("select",accountId=key))
    if provider=="google":
        account.switch_profile.assert_awaited_once_with("fixture-private")
    else:
        assert remote.discover.await_args.args[0].apiKey.get_secret_value()=="fixture-private"
    assert len(asyncio.run(call("remove",accountId=key))) == 1 and key not in db
    with pytest.raises(ValueError):
        asyncio.run(call("select",accountId=key))


def test_invalid_account_preserves_existing_login(tmp_path):
    original = {"bound":True, "email":"user@example.org"}
    a = auth.AuthManager(tmp_path, store=object(), client=object())
    a._tokens = original
    with pytest.raises(auth.ProviderError):
        asyncio.run(a.switch_profile("{}"))
    assert a._tokens is original and not a.login_pending


def test_runpod_rest():
    row = dict(id="pod",desiredStatus="RUNNING",publicIp="example.org",portMappings={"22":2233},
               machine={"gpuDisplayName":"T4"})
    info, addr = next(cloud.instances("runpod",[row]))
    assert addr == ("root","example.org",2233) and info["gpu"]=="T4"
    row["desiredStatus"]="EXITED"
    assert next(cloud.instances("runpod",[row]))[1] is None


def test_no_switch_when_connected_or_recovery(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from bettercolab_backend import main
    app = main.create_app(state_dir=tmp_path, contracts_root=CONTRACT_ROOT)
    with TestClient(app, base_url="http://localhost:8765") as c:
        switch = AsyncMock()
        monkeypatch.setattr(app.state.auth, "switch_profile", switch)
        monkeypatch.setattr(app.state.runtime, "status", AsyncMock(return_value={"state":"connected"}))
        payload = {"action":"addGoogle"}
        assert c.post("/api/v1/accounts",json=payload).status_code == 409
        monkeypatch.setattr(app.state.runtime, "status", AsyncMock(return_value={"state":"disconnected"}))
        app.state.jobs.recovery = "pending"
        assert c.post("/api/v1/accounts",json=payload).status_code == 409
        switch.assert_not_awaited()


def test_google_profile_commit_only_after_validation(tmp_path, monkeypatch):
    records = []
    a = auth.AuthManager(tmp_path, store=SimpleNamespace(set=records.append), client=object())
    async def complete(candidate):
        record = {"method":"custom","email":"example@example.org","refresh_token":"fixture"}
        candidate._tokens = record
        await candidate._persist(record)
    monkeypatch.setattr(auth.AuthManager,"login",complete)
    asyncio.run(a.switch_profile(None))
    assert len(records)==1 and json.loads(records[0])==a._tokens and a._restored
