"""SSH transport regressions. Only loopback endpoints and synthetic keys/tokens are used."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from bettercolab_backend import provider as mod
from bettercolab_backend.auth import ProviderError

RT = mod.Runtime("fixture", "https://fixture.prod.colab.dev", "TOKEN_NEVER_ECHO", "T4", "T4")
PUBLIC = "ssh-ed25519 FAKE_USER_KEY"
SENSITIVE = (RT.proxy_token, PUBLIC, "private@example.test", "STDERR_PRIVATE", "/colab/ssh?")


def key(n):
    # RFC 4253 string fields for ssh-ed25519 host key, not a client credential.
    return base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes([n]) * 32).decode()


@asynccontextmanager
async def subject(tmp_path):
    (tmp_path / "ssh").mkdir(exist_ok=True)
    async with httpx.AsyncClient(trust_env=False) as client:
        p = mod.ColabProvider(None, tmp_path, client=client)
        lines = []

        async def progress(msg):
            lines.append(msg)

        p.set_observers(progress=progress)
        yield p, lines


@asynccontextmanager
async def ws_fixture(monkeypatch, handler, *, reject=None):
    # Use the shipped WebSocket implementation to encode/decode actual frames.
    # Rewrite only the already constructed WSS authority to our isolated peer.
    async with serve(handler, "127.0.0.1", 0, process_request=reject) as srv:
        port = srv.sockets[0].getsockname()[1]
        calls = []

        def local_dial(url, **kwargs):
            parsed = urlsplit(url)
            assert parsed.scheme == "wss" and parsed.hostname == "fixture.prod.colab.dev"
            assert parsed.path == "/colab/ssh"
            calls.append((parse_qs(parsed.query), kwargs))
            return connect(f"ws://127.0.0.1:{port}{parsed.path}?{parsed.query}",
                           **{**kwargs, "proxy": None})

        monkeypatch.setattr(mod, "ws_connect", local_dial)
        yield calls


def check_private(*lines):
    for line in lines:
        assert not any(secret in line for secret in (*SENSITIVE, key(1), key(2)))


@pytest.mark.parametrize("first", ["SSH-2.0-test-雪\r\n", b"SSH-2.0-test\r\n"])
def test_wire_handshake_and_bidirectional_bytes(tmp_path, monkeypatch, first):
    upload = b"\0\xffSSH\0"
    binary = b"\xff\0\xfe"

    async def run():
        seen = []

        async def remote(ws):
            seen.append(ws.request.headers)
            await ws.send(first)
            seen.append(await ws.recv())
            await ws.send(binary)

        async with subject(tmp_path) as (p, logs), ws_fixture(monkeypatch, remote) as calls:
            async with await p._relay(RT, PUBLIC) as relay:
                r, w = await asyncio.open_connection("127.0.0.1", p._server_port(relay))
                try:
                    first_bytes = first.encode("utf-8") if isinstance(first, str) else first
                    assert await asyncio.wait_for(r.readexactly(len(first_bytes)), 2) == first_bytes
                    w.write(upload)
                    await w.drain()
                    assert await asyncio.wait_for(r.read(), 2) == binary
                finally:
                    w.close()
                    await w.wait_closed()
            assert len(calls) == 1
            query = calls[0][0]
            assert query["colab-runtime-proxy-token"] == [RT.proxy_token]
            assert query["colab-client-agent"] == ["colab-cli", "ssh-mode-proxy"]
            hdr, got = seen
            assert hdr["X-Colab-Ssh-Pubkey"] == PUBLIC
            assert hdr["X-Colab-Client-Agent"] == "colab-cli"
            assert "Origin" not in hdr and "Sec-WebSocket-Extensions" not in hdr
            assert "Authorization" not in hdr
            assert got == upload
            assert not p._relay_tasks
            check_private(*logs)
    asyncio.run(run())


class PinRunner:
    """Predictable subprocess outcome; consumes the actual local relay before writing probe known_hosts."""
    def __init__(self, port, alias, probe_path, kind, started):
        self.port, self.alias, self.probe_path, self.kind, self.started = port, alias, probe_path, kind, started
        self.returncode = None
        self.stopped = False
        self.reaped = False

    async def communicate(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            if self.kind == "hang":
                await asyncio.wait_for(r.readuntil(b"\n"), 2)
                self.started.set()
                await asyncio.Future()
            await asyncio.wait_for(r.read(), 2)
            self.started.set()
            good = f"{self.alias} ssh-ed25519 {key(1)}"
            lines = {
                "ok": [good, good],
                "nonzero": [],
                "empty": [],
                "badblob": [f"{self.alias} ssh-ed25519 " + "A" * 68],
                "wronghost": [f"[192.0.2.1]:{self.port} ssh-ed25519 {key(1)}"],
                "multiple": [good, f"[{self.alias}]:{self.port} ssh-ed25519 {key(2)}"],
                "forged": [good],  # fabricated probe file without a single WS payload
            }
            if lines[self.kind]:
                self.probe_path.write_text("\n".join(lines[self.kind]) + "\n", encoding="ascii")
            self.returncode = 4 if self.kind == "nonzero" else 255
            self.reaped = True
            return b"", b"STDERR_PRIVATE private@example.test"
        finally:
            w.close()
            await w.wait_closed()

    def kill(self):
        self.stopped = True
        self.returncode = -9

    def terminate(self):
        self.stopped = True
        self.returncode = -15

    async def wait(self):
        self.reaped = True
        return self.returncode


def inject_scanner(monkeypatch, kind):
    from pathlib import Path
    from bettercolab_backend import ssh_transport

    procs = []
    started = asyncio.Event()

    async def spawn(exe, *args, **kwargs):
        assert exe == "ssh" and "root@127.0.0.1" in args
        assert "StrictHostKeyChecking=accept-new" in args
        assert "PreferredAuthentications=none" in args
        assert "HashKnownHosts=no" in args
        assert f"KexAlgorithms={ssh_transport.SAFE_KEX_ALGORITHMS}" in args
        alias = next(a.split("=", 1)[1] for a in args if isinstance(a, str) and a.startswith("HostKeyAlias="))
        ukh = next(a.split("=", 1)[1].strip('"') for a in args if isinstance(a, str) and a.startswith("UserKnownHostsFile="))
        proc = PinRunner(int(args[args.index("-p") + 1]), alias, Path(ukh), kind, started)
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return procs, started


async def banner_remote(ws):
    await ws.send(b"SSH-2.0-test\r\n")


async def empty_remote(ws):
    return


@pytest.mark.parametrize("kind", ["ok", "nonzero", "empty", "badblob", "wronghost", "multiple", "forged"])
def test_pin_fails_closed_and_diagnostics_are_private(tmp_path, monkeypatch, kind):
    async def run():
        async with subject(tmp_path) as (p, logs), ws_fixture(
            monkeypatch, empty_remote if kind == "forged" else banner_remote
        ):
            procs, _ = inject_scanner(monkeypatch, kind)
            if kind == "ok":
                alias, path = await p._known_hosts(RT, PUBLIC)
                assert path.parent == tmp_path / "ssh"
                assert path.read_text("ascii").split() == [alias, "ssh-ed25519", key(1)]
                assert (alias, path) == await p._known_hosts(RT, PUBLIC)
                assert not list((tmp_path / "ssh").glob(".probe-*"))
            else:
                with pytest.raises(ProviderError) as exc:
                    await p._known_hosts(RT, PUBLIC)
                diag = str(exc.value)
                check_private(diag, *logs)
                assert not list((tmp_path / "ssh").iterdir())
                assert p._known_identity is None
                assert "pin=" in diag
                if kind == "nonzero":
                    assert "rc=4" in diag
                elif kind == "multiple":
                    assert "keys=2" in diag
                elif kind == "forged":
                    assert "frame=none" in diag
                else:
                    assert "keys=0" in diag
            assert len(procs) == 1 and procs[0].reaped
            assert not p._relay_tasks
    asyncio.run(run())


def test_ws_refusal_keeps_http_status_not_server_body(tmp_path, monkeypatch):
    def reject(conn, request):
        return conn.respond(403, "private@example.test TOKEN_NEVER_ECHO")

    async def run():
        async with subject(tmp_path) as (p, logs), ws_fixture(monkeypatch, empty_remote, reject=reject):
            inject_scanner(monkeypatch, "empty")
            with pytest.raises(ProviderError) as exc:
                await p._known_hosts(RT, PUBLIC)
            diag = str(exc.value)
            assert "http=403" in diag and "frame=none" in diag
            check_private(diag, *logs)
            assert p._known_identity is None and not p._relay_tasks
    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True], ids=["scan-timeout", "user-cancel"])
def test_interrupted_scan_terminates_child_and_closes_relay(tmp_path, monkeypatch, cancel):
    from bettercolab_backend import ssh_transport

    async def run():
        ws_closed = asyncio.Event()

        async def slow_peer(ws):
            await ws.send(b"SSH-2.0-test\r\n")
            await ws.wait_closed()
            ws_closed.set()

        async with subject(tmp_path) as (p, logs), ws_fixture(monkeypatch, slow_peer):
            procs, started = inject_scanner(monkeypatch, "hang")
            monkeypatch.setattr(ssh_transport, "KEYSCAN_PROCESS_TIMEOUT", 5.0 if cancel else 0.15)
            task = asyncio.create_task(p._known_hosts(RT, PUBLIC))
            await asyncio.wait_for(started.wait(), 1)
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
            else:
                with pytest.raises(ProviderError) as exc:
                    await asyncio.wait_for(task, 1)
                check_private(str(exc.value), *logs)
            proc, = procs
            assert proc.stopped and proc.reaped
            await asyncio.wait_for(ws_closed.wait(), 1)
            assert p._known_identity is None and not p._relay_tasks
            with pytest.raises(OSError):
                await asyncio.open_connection("127.0.0.1", proc.port)
    asyncio.run(run())


def test_cancel_ssh_process_launch_closes_unused_listener(tmp_path, monkeypatch):
    async def run():
        async with subject(tmp_path) as (p, _):
            spawned = asyncio.Event()
            captured = {}

            async def start_ssh(exe, *args, **kwargs):
                assert exe == "ssh"
                captured["port"] = int(args[args.index("-p") + 1])
                spawned.set()
                await asyncio.Future()

            async def identity():
                return tmp_path / "testkey", PUBLIC

            async def pin(*args):
                return "bettercolab-fixture", tmp_path / "fixture.known_hosts"

            async def token(*args):
                return None

            monkeypatch.setattr(p, "_key", identity)
            monkeypatch.setattr(p, "_known_hosts", pin)
            monkeypatch.setattr(p, "_ensure_runtime_token", token)
            monkeypatch.setattr(asyncio, "create_subprocess_exec", start_ssh)
            task = asyncio.create_task(p._ssh(RT, []))
            await asyncio.wait_for(spawned.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            with pytest.raises(OSError):
                await asyncio.open_connection("127.0.0.1", captured["port"])
            assert not p._ssh_processes and not p._relay_tasks
    asyncio.run(run())


def test_cancel_keygen_reaps_the_launched_child(tmp_path, monkeypatch):
    async def run():
        async with subject(tmp_path) as (p, _):
            started = asyncio.Event()
            stop = asyncio.Event()
            reaped = asyncio.Event()

            class KeyGen:
                returncode = None

                async def wait(self):
                    started.set()
                    await stop.wait()
                    reaped.set()
                    return self.returncode

                def kill(self):
                    self.returncode = -9
                    stop.set()

                def terminate(self):
                    self.kill()

            async def create(exe, *args, **opts):
                assert exe == "ssh-keygen"
                return KeyGen()

            monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
            task = asyncio.create_task(p._key())
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert stop.is_set() and reaped.is_set()
    asyncio.run(run())


def _ssh_str(data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + data


def _kexinit_packet(hostkeys: bytes, kex: bytes = b"curve25519-sha256") -> bytes:
    payload = b"\x14" + (b"\x01" * 16) + _ssh_str(kex) + _ssh_str(hostkeys) + (_ssh_str(b"aes128-ctr") * 6) + (_ssh_str(b"") * 2) + b"\x00" + (0).to_bytes(4, "big")
    pad_len = 8 - ((len(payload) + 5) % 8)
    if pad_len < 4:
        pad_len += 8
    pkt_len = 1 + len(payload) + pad_len
    return b"SSH-2.0-OpenSSH_8.9\r\n" + pkt_len.to_bytes(4, "big") + bytes([pad_len]) + payload + (b"\x00" * pad_len)


def _ecdsa_nistp256_b64(seed: int = 7) -> str:
    blob = _ssh_str(b"ecdsa-sha2-nistp256") + _ssh_str(b"nistp256") + _ssh_str(b"\x04" + bytes([seed]) * 64)
    return base64.b64encode(blob).decode("ascii")


def _rsa_b64(bits: int = 2048, seed: int = 0xAB) -> str:
    mod_bytes = (1 << (bits - 1)).to_bytes(bits // 8, "big")
    if mod_bytes[-1] == 0:
        mod_bytes = mod_bytes[:-1] + bytes([seed | 1])
    blob = _ssh_str(b"ssh-rsa") + _ssh_str(b"\x01\x00\x01") + _ssh_str(mod_bytes)
    return base64.b64encode(blob).decode("ascii")


def test_kexinit_parser_extracts_only_allowlisted_hostkeys():
    from bettercolab_backend import ssh_transport

    packet = _kexinit_packet(
        b"SECRET_HOSTKEY,ecdsa-sha2-nistp256,custom@vendor.example,rsa-sha2-512,rsa-sha2-256,ecdsa-sha2-nistp256",
        kex=b"curve25519-sha256,TOKEN_NEVER_ECHO",
    )
    parsed = ssh_transport._parse_kexinit_hostkeys(packet)
    assert parsed == ("ecdsa-sha2-nistp256", "rsa-sha2-512", "rsa-sha2-256")
    # Chunked banner + packet delivery must wait cleanly without failing.
    assert ssh_transport._parse_kexinit_hostkeys(packet[:12]) is None


@pytest.mark.parametrize("offered,expected_line_type,expected_algos", [
    (b"ecdsa-sha2-nistp256,rsa-sha2-512", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp256"),
    (b"rsa-sha2-512,rsa-sha2-256", "ssh-rsa", "rsa-sha2-512,rsa-sha2-256"),
])
def test_pin_accepts_ecdsa_and_rsa_hostkeys_over_safe_kex(tmp_path, monkeypatch, offered, expected_line_type, expected_algos):
    from pathlib import Path
    from bettercolab_backend import ssh_transport

    ecdsa_b64 = _ecdsa_nistp256_b64()
    rsa_b64 = _rsa_b64(2048)
    weak_rsa_b64 = _rsa_b64(1024)
    assert ssh_transport._valid_host_key_entry(b"ssh-rsa", weak_rsa_b64.encode("ascii"), "rsa") is None

    async def kex_remote(ws):
        await ws.send(_kexinit_packet(offered))

    class NegotiatingPinRunner:
        def __init__(self, port, alias, probe_path):
            self.port, self.alias, self.probe_path = port, alias, probe_path
            self.returncode = None

        async def communicate(self):
            r, w = await asyncio.open_connection("127.0.0.1", self.port)
            try:
                await asyncio.wait_for(r.read(), 2)
                self.returncode = 255
                key_val = ecdsa_b64 if expected_line_type.startswith("ecdsa") else rsa_b64
                out = f"{self.alias} {expected_line_type} {key_val}\n"
                if expected_line_type == "ssh-rsa":
                    # A weak 1024-bit RSA key returned alongside a valid 2048-bit key must be ignored.
                    out += f"[{self.alias}]:{self.port} ssh-rsa {weak_rsa_b64}\n"
                self.probe_path.write_text(out, encoding="ascii")
                return b"", b""
            finally:
                w.close()
                await w.wait_closed()

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def run():
        seen = []

        async def spawn(exe, *args, **kwargs):
            assert exe == "ssh"
            assert f"KexAlgorithms={ssh_transport.SAFE_KEX_ALGORITHMS}" in args
            assert f"HostKeyAlgorithms={ssh_transport.PIN_HOST_KEY_ALGORITHMS}" in args
            alias = next(a.split("=", 1)[1] for a in args if isinstance(a, str) and a.startswith("HostKeyAlias="))
            ukh = next(a.split("=", 1)[1].strip('"') for a in args if isinstance(a, str) and a.startswith("UserKnownHostsFile="))
            seen.append(exe)
            return NegotiatingPinRunner(int(args[args.index("-p") + 1]), alias, Path(ukh))

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        async with subject(tmp_path) as (p, logs), ws_fixture(monkeypatch, kex_remote):
            alias, path = await p._known_hosts(RT, PUBLIC)
            assert seen == ["ssh"]
            expected_key = ecdsa_b64 if expected_line_type.startswith("ecdsa") else rsa_b64
            assert path.read_text("ascii").split() == [alias, expected_line_type, expected_key]
            assert not list((tmp_path / "ssh").glob(".probe-*"))
            assert p._known_host_key_algos == expected_algos
            assert any(expected_line_type in line for line in logs)
            check_private(*logs)

    asyncio.run(run())


def test_windows_ssh_command_accepts_known_hosts_options(tmp_path):
    import os
    import shutil
    import subprocess
    from bettercolab_backend import ssh_transport

    ssh_exe = shutil.which("ssh")
    if not ssh_exe:
        pytest.skip("OpenSSH client not installed")
    known = tmp_path / "host.known_hosts"
    known.write_text(f"bettercolab-test ecdsa-sha2-nistp256 {_ecdsa_nistp256_b64()}\n", encoding="ascii")
    pin_res = subprocess.run(
        [
            ssh_exe, "-G", "-F", "none", "-T", "-p", "2222",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "HashKnownHosts=no",
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "PreferredAuthentications=none",
            "-o", f"KexAlgorithms={ssh_transport.SAFE_KEX_ALGORITHMS}",
            "-o", f"HostKeyAlgorithms={ssh_transport.PIN_HOST_KEY_ALGORITHMS}",
            "-o", "HostKeyAlias=bettercolab-test",
            "-o", f'UserKnownHostsFile="{known.as_posix()}"',
            "-o", f'GlobalKnownHostsFile="{os.devnull}"',
            "root@127.0.0.1", "exit 0",
        ],
        capture_output=True, text=True, timeout=10,
    )
    assert pin_res.returncode == 0, pin_res.stderr
    assert "stricthostkeychecking accept-new" in pin_res.stdout.lower()
    assert f"kexalgorithms {ssh_transport.SAFE_KEX_ALGORITHMS}" in pin_res.stdout.lower()

    res = subprocess.run(
        [
            ssh_exe, "-G", "-F", "none", "-p", "2222",
            "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", f"KexAlgorithms={ssh_transport.SAFE_KEX_ALGORITHMS}",
            "-o", "HostKeyAlgorithms=ecdsa-sha2-nistp256", "-o", "HostKeyAlias=bettercolab-test",
            "-o", f'UserKnownHostsFile="{known.as_posix()}"',
            "-o", f'GlobalKnownHostsFile="{os.devnull}"',
            "root@127.0.0.1",
        ],
        capture_output=True, text=True, timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert "hostkeyalgorithms ecdsa-sha2-nistp256" in res.stdout.lower()
