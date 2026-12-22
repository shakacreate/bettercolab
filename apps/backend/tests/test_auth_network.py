"""Actual local browser callback / mock Google transport, synthetic gcloud process, local proxy only."""
import asyncio
import json
import os
from pathlib import Path
import stat
import sys

import httpx
import pytest

from bettercolab_backend import adc
from bettercolab_backend.auth import AuthManager, ProviderError
from bettercolab_backend.config import ConfigStore
from bettercolab_backend.main import create_app
from bettercolab_backend.models import AppConfigPatch
from bettercolab_backend.network import ExternalHttp, proxy_url, ws_proxy
from fastapi.testclient import TestClient
from test_native_provider import MemoryCredentials


def test_adc_uses_official_fixed_argv_ephemeral_profile_and_verifies_colab(tmp_path,monkeypatch):
    audit = tmp_path / "audit"
    cli = tmp_path / "gcloud-test"
    cli.write_text("#!"+sys.executable+"\n"+"""
import json,os,sys
from pathlib import Path
home=Path(os.environ['CLOUDSDK_CONFIG'])
assert Path.cwd()==home and not os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
assert os.environ['HTTP_PROXY']=='http://127.0.0.1:7890'
with Path(os.environ['BC_TEST_AUDIT']).open('a') as f:
 f.write(json.dumps([str(home),sys.argv[1:]])+'\\n')
p=home/'application_default_credentials.json'
if sys.argv[3]=='login':
 assert not p.exists() and '--disable-quota-project' in sys.argv
 p.write_text(json.dumps({'type':'authorized_user','client_id':'fixture','client_secret':'fixture','refresh_token':'fixture-refresh'}))
elif sys.argv[3]=='print-access-token':
 assert p.exists(); print('fixture-short-token')
else: sys.exit(2)
""")
    cli.chmod(0o700)
    monkeypatch.setattr(adc,"executable",lambda:str(cli))
    monkeypatch.setenv("BC_TEST_AUDIT",str(audit))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS",str(tmp_path/"should-not-read"))
    seen=[]
    def mock(req):
        assert req.headers["Authorization"] == "Bearer fixture-short-token"
        assert req.method == "GET"
        seen.append(req.url.path)
        if req.url.path == "/v1/userinfo":
            return httpx.Response(200,json={"email_verified":True,"email":"fixture@example.org","sub":"fixture"})
        assert req.url.path=="/tun/m/assignments"
        return httpx.Response(200,text=")]}'\n"+json.dumps({"assignments":[]}))
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as c:
            store=MemoryCredentials()
            a=AuthManager(tmp_path,store=store,client=c,proxy_setting=lambda:"http://127.0.0.1:7890")
            result=await a.login("auto")
            assert result=={"authenticated":True,"authMethod":"adc","adcAvailable":True,"driveMounted":False,
                           "customClientConfigured":False,"email":"f***@example.org"}
            assert "fixture-short-token" not in store.data and "token" not in str(result)
            # Restart: only use this app's stored account; gcloud's global config never touched.
            b=AuthManager(tmp_path,store=store,client=c,proxy_setting=lambda:"http://127.0.0.1:7890")
            assert not (await b.status())["authenticated"]
            assert (await b.login("adc"))["authenticated"]
            await b.logout()
            assert store.data is None
    if os.name=="nt":
        # Windows CI should use a cmd wrapper around the same fixture script, not a POSIX shebang.
        wrapper=tmp_path/"gcloud-test.cmd"
        wrapper.write_text('@echo off\r\n"'+sys.executable+'" "'+str(cli)+'" %*\r\n')
        monkeypatch.setattr(adc,"executable",lambda:str(wrapper))
    asyncio.run(scenario())
    rows=[json.loads(line) for line in audit.read_text().splitlines()]
    assert [args[2] for _,args in rows] == ["login","print-access-token","print-access-token"]
    assert "--scopes="+",".join(adc.SCOPES) in rows[0][1]
    assert not any(Path(home).exists() for home,_ in rows)
    assert seen==["/v1/userinfo","/tun/m/assignments"]*2


def test_invalid_or_unverified_adc_does_not_bind(tmp_path,monkeypatch):
    async def authorize(_):
        return {"type":"authorized_user","client_id":"fixture","client_secret":"fixture","refresh_token":"fixture"},"never-log-this-token"
    monkeypatch.setattr(adc,"authorize",authorize)
    def response(req):
        if req.url.path=="/v1/userinfo":
            return httpx.Response(200,json={"email_verified":True,"email":"fixture@example.org","sub":"fixture"})
        assert req.method=="GET" and req.url.path=="/tun/m/assignments"
        return httpx.Response(403,text="never-log-this-token")
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as c:
            store=MemoryCredentials();a=AuthManager(tmp_path,store=store,client=c)
            with pytest.raises(ProviderError,match="Colab") as err: await a.login("adc")
            assert "never-log-this-token" not in str(err.value) and not store.data
            assert not (await a.status())["authenticated"]
    asyncio.run(scenario())


def test_google_wait_can_be_cancelled_without_a_gpu(tmp_path,monkeypatch):
    async def scenario():
        started=asyncio.Event();cancelled=asyncio.Event()
        async def waiting(_):
            started.set()
            try:
                await asyncio.sleep(90)
            finally:
                cancelled.set()
        monkeypatch.setattr(adc,"authorize",waiting)
        a=AuthManager(tmp_path,store=MemoryCredentials())
        task=asyncio.create_task(a.login("adc"))
        await started.wait()
        assert not (await asyncio.wait_for(a.status(),1))["authenticated"]
        assert not (await asyncio.wait_for(a.cancel(),1))["authenticated"]
        with pytest.raises(ProviderError,match="取消"): await task
        assert cancelled.is_set() and not a.login_pending
        await a.close()
    asyncio.run(scenario())


def test_config_proxy_validation_and_ws_no_local_proxy(tmp_path):
    cfg=ConfigStore(tmp_path)
    value="http://127.0.0.1:7890"
    assert cfg.patch(AppConfigPatch(networkProxyUrl=value)).networkProxyUrl == value
    for bad in ("http://name:pass@127.0.0.1:1","file:///x","socks5://host:1080",
                "http://127.0.0.1/path","http://host:0","http://host/?query=secret","http://host/#x"):
        with pytest.raises(ValueError): cfg.patch(AppConfigPatch(networkProxyUrl=bad))
    assert ws_proxy("wss://elsewhere.example",value)==value and ws_proxy("wss://elsewhere.example","") is True
    for local in ("ws://localhost:8765","ws://127.0.0.1:8188","ws://[::1]:987"):
        assert ws_proxy(local,value) is None and ws_proxy(local,"") is None
    app=create_app(state_dir=tmp_path)
    with TestClient(app,base_url="http://localhost:8765") as c:
        assert c.get("/api/v1/config").json()["networkProxyUrl"]==value
        assert c.post("/api/v1/auth/cancel").json()["authenticated"] is False


def test_external_http_uses_configured_proxy_and_bypasses_local_even_without_no_proxy(monkeypatch):
    async def scenario():
        tracks=[]
        async def handle(reader,writer):
            line=await reader.readline()
            tracks.append(line.decode().strip())
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain();writer.close();await writer.wait_closed()
        proxy=await asyncio.start_server(handle,"127.0.0.1",0)
        local=await asyncio.start_server(handle,"127.0.0.1",0)
        async with proxy,local:
            address=f"http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}"
            for key in ("HTTP_PROXY","HTTPS_PROXY","http_proxy","https_proxy"):
                monkeypatch.setenv(key,address)
            for key in ("NO_PROXY","no_proxy"):
                monkeypatch.delenv(key,raising=False)
            for configured in (address,""):
                h=ExternalHttp(5,lambda:configured)
                assert (await h.get("http://remote.example/network-test")).text=="ok"
                assert (await h.get(f"http://127.0.0.1:{local.sockets[0].getsockname()[1]}/direct")).text=="ok"
                await h.aclose()
        assert tracks==["GET http://remote.example/network-test HTTP/1.1","GET /direct HTTP/1.1"]*2
    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "nt", reason="Windows 官方 SDK 常见安装路径自动扫描仅在 Windows 验证")
def test_adc_discovers_windows_standard_sdk_location_without_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("ProgramFiles", raising=False)
    cmd = tmp_path / "Google" / "Cloud SDK" / "google-cloud-sdk" / "bin" / "gcloud.cmd"
    cmd.parent.mkdir(parents=True)
    cmd.write_text("@echo off\r\n", encoding="utf-8")
    assert adc.executable() == str(cmd)


def test_cancelling_initial_keyring_read_does_not_discard_saved_login(tmp_path, monkeypatch):
    async def scenario():
        waiting_for_keyring = asyncio.Event()
        removed = asyncio.Event()
        reads = 0
        real_to_thread = asyncio.to_thread
        record = {"type": "authorized_user", "client_id": "fixture", "client_secret": "fixture",
                  "refresh_token": "existing-refresh-fixture"}
        store = MemoryCredentials()
        store.set(json.dumps({"method": "adc", "email": "fixture@example.org", "adc": record}))

        async def delayed_read(fn, *args, **kwargs):
            nonlocal reads
            if fn == store.get:
                reads += 1
                if reads == 1:
                    waiting_for_keyring.set()
                    try:
                        await asyncio.Future()
                    finally:
                        removed.set()
            return await real_to_thread(fn, *args, **kwargs)

        async def restore(saved, _proxy):
            assert saved == record
            return "local-access-fixture"

        async def no_browser(*args):
            pytest.fail("cancelled keyring read must not turn saved consent into new browser consent")

        def google(req):
            assert req.headers["Authorization"] == "Bearer local-access-fixture"
            if req.url.path == "/v1/userinfo":
                return httpx.Response(200, json={"sub": "fixture", "email_verified": True,
                                                "email": "fixture@example.org"})
            assert req.url.path == "/tun/m/assignments"
            return httpx.Response(200, json={"assignments": []})

        monkeypatch.setattr(adc, "executable", lambda: "fixture-gcloud")
        monkeypatch.setattr(adc, "authorize", no_browser)
        monkeypatch.setattr(adc, "refresh", restore)
        monkeypatch.setattr(asyncio, "to_thread", delayed_read)
        async with httpx.AsyncClient(transport=httpx.MockTransport(google)) as http:
            auth = AuthManager(tmp_path, store=store, client=http)
            first = asyncio.create_task(auth.login())
            await asyncio.wait_for(waiting_for_keyring.wait(), 1)
            assert not (await asyncio.wait_for(auth.status(), 1))["authenticated"]
            cancelled = await asyncio.wait_for(auth.cancel(), 1)
            with pytest.raises(ProviderError, match="取消"):
                await first
            assert removed.is_set() and reads == 2
            assert not cancelled["authenticated"] and cancelled["email"] == "f***@example.org"
            assert (await auth.login())["authenticated"]
            assert reads == 2

    asyncio.run(scenario())
