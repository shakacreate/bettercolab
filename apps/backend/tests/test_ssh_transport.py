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
    (tmp_path / "ssh").mkdir(parents=True, exist_ok=True)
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
            "-o", "StrictHostKeyChecking=yes", "-o", "CheckHostIP=no",
            "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", f"KexAlgorithms={ssh_transport.SAFE_KEX_ALGORITHMS}",
            "-o", "HostKeyAlgorithms=ecdsa-sha2-nistp256", "-o", "HostKeyAlias=bettercolab-test",
            "-o", f'UserKnownHostsFile="{known.as_posix()}"',
            "-o", "GlobalKnownHostsFile=none",
            "root@127.0.0.1",
        ],
        capture_output=True, text=True, timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert "hostkeyalgorithms ecdsa-sha2-nistp256" in res.stdout.lower()
    assert "globalknownhostsfile none" in res.stdout.lower()


def _real_ssh_packet(payload: bytes) -> bytes:
    pad_len = 8 - ((len(payload) + 5) % 8)
    if pad_len < 4:
        pad_len += 8
    pkt_len = 1 + len(payload) + pad_len
    return pkt_len.to_bytes(4, "big") + bytes([pad_len]) + payload + (b"\x00" * pad_len)


def _real_ssh_mpint(raw: bytes) -> bytes:
    raw = raw.lstrip(b"\x00")
    if not raw:
        return (0).to_bytes(4, "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _ssh_str(raw)


def _make_real_ed25519_host_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    priv = ed25519.Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    blob = _ssh_str(b"ssh-ed25519") + _ssh_str(pub_raw)
    b64 = base64.b64encode(blob).decode("ascii")
    return priv, blob, b64


def _make_real_ssh_ws_handler(host_priv, host_blob, *, prepend_ignore: bool = False):
    import hashlib
    import hmac
    import os
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    server_banner = b"SSH-2.0-OpenSSH_8.9p1 BetterColabFixture"

    def derive(k_mpint, h, letter, length):
        out = hashlib.sha256(k_mpint + h + letter + h).digest()
        while len(out) < length:
            out += hashlib.sha256(k_mpint + h + out).digest()
        return out[:length]

    async def handler(ws):
        buf = bytearray()

        async def readexactly(n):
            while len(buf) < n:
                msg = await ws.recv()
                buf.extend(msg if isinstance(msg, bytes) else msg.encode("utf-8"))
            out = bytes(buf[:n])
            del buf[:n]
            return out

        async def readline():
            while True:
                idx = buf.find(b"\n")
                if idx != -1:
                    out = bytes(buf[: idx + 1])
                    del buf[: idx + 1]
                    return out
                msg = await ws.recv()
                buf.extend(msg if isinstance(msg, bytes) else msg.encode("utf-8"))

        async def recv_plain():
            hdr = await asyncio.wait_for(readexactly(4), 5)
            plen = int.from_bytes(hdr, "big")
            body = await asyncio.wait_for(readexactly(plen), 5)
            return body[1 : plen - body[0]]

        try:
            await ws.send(server_banner + b"\r\n")
            c_banner = (await asyncio.wait_for(readline(), 5)).rstrip(b"\r\n")
            kexinit_s = (
                b"\x14" + os.urandom(16)
                + _ssh_str(b"curve25519-sha256")
                + _ssh_str(b"ssh-ed25519")
                + _ssh_str(b"aes128-ctr") * 2
                + _ssh_str(b"hmac-sha2-256") * 2
                + _ssh_str(b"none") * 2
                + _ssh_str(b"") * 2
                + b"\x00" + (0).to_bytes(4, "big")
            )
            prefix = _real_ssh_packet(b"\x02" + _ssh_str(b"noop")) if prepend_ignore else b""
            await ws.send(prefix + _real_ssh_packet(kexinit_s))

            kexinit_c = await recv_plain()
            ecdh_init = await recv_plain()
            q_c_len = int.from_bytes(ecdh_init[1:5], "big")
            q_c = ecdh_init[5 : 5 + q_c_len]

            s_priv = x25519.X25519PrivateKey.generate()
            q_s = s_priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            shared = s_priv.exchange(x25519.X25519PublicKey.from_public_bytes(q_c))
            k_mpint = _real_ssh_mpint(shared)
            h_hash = hashlib.sha256(
                _ssh_str(c_banner) + _ssh_str(server_banner) + _ssh_str(kexinit_c) + _ssh_str(kexinit_s)
                + _ssh_str(host_blob) + _ssh_str(q_c) + _ssh_str(q_s) + k_mpint
            ).digest()
            sig_blob = _ssh_str(b"ssh-ed25519") + _ssh_str(host_priv.sign(h_hash))
            reply = b"\x1f" + _ssh_str(host_blob) + _ssh_str(q_s) + _ssh_str(sig_blob)
            await ws.send(_real_ssh_packet(reply) + _real_ssh_packet(b"\x15"))

            c_nk = await recv_plain()
            if c_nk[:1] != b"\x15":
                return

            dec = Cipher(algorithms.AES(derive(k_mpint, h_hash, b"C", 16)),
                         modes.CTR(derive(k_mpint, h_hash, b"A", 16))).decryptor()
            enc = Cipher(algorithms.AES(derive(k_mpint, h_hash, b"D", 16)),
                         modes.CTR(derive(k_mpint, h_hash, b"B", 16))).encryptor()
            mac_s2c = derive(k_mpint, h_hash, b"F", 32)
            seq_s = 4 if prepend_ignore else 3

            async def recv_enc():
                hdr = dec.update(await asyncio.wait_for(readexactly(4), 5))
                plen = int.from_bytes(hdr, "big")
                body = dec.update(await asyncio.wait_for(readexactly(plen), 5))
                await asyncio.wait_for(readexactly(32), 5)
                return body[1 : plen - body[0]]

            async def send_enc(payload: bytes):
                nonlocal seq_s
                pad_len = 16 - ((len(payload) + 5) % 16)
                if pad_len < 4:
                    pad_len += 16
                pkt_len = 1 + len(payload) + pad_len
                plain = pkt_len.to_bytes(4, "big") + bytes([pad_len]) + payload + (b"\x00" * pad_len)
                mac = hmac.new(mac_s2c, seq_s.to_bytes(4, "big") + plain, hashlib.sha256).digest()
                seq_s += 1
                await ws.send(enc.update(plain) + mac)

            req = await recv_enc()
            if req[:1] == b"\x05":
                slen = int.from_bytes(req[1:5], "big")
                await send_enc(b"\x06" + _ssh_str(req[5 : 5 + slen]))
            ua = await recv_enc()
            if ua[:1] == b"\x32":
                await send_enc(b"\x33" + _ssh_str(b"publickey") + b"\x00")
            try:
                await asyncio.wait_for(ws.recv(), 2)
            except Exception:
                pass
        except Exception:
            pass

    return handler


def _find_bundled_ssh_for_test():
    import os
    from pathlib import Path

    env_path = os.environ.get("BETTERCOLAB_TEST_BUNDLED_SSH")
    if env_path and Path(env_path).is_file():
        return Path(env_path)
    repo_root = Path(__file__).resolve().parents[3]
    for candidate in (
        repo_root / "apps" / "desktop" / "src-tauri" / "binaries" / "runtime" / "ssh.exe",
        repo_root.parent / "unpacked-installer" / "runtime" / "ssh.exe",
    ):
        if candidate.is_file():
            return candidate
    return None


def test_stderr_kind_classifies_all_pin_failures_without_leaking():
    from bettercolab_backend import ssh_transport

    cases = [
        (b"", "none"),
        (b"Warning: Permanently added 'x'\r\nroot@127.0.0.1: Permission denied (publickey).\r\n", "auth-none-rejected"),
        (b"Failed to add the host to the list of known hosts (C:/secret).\r\nPermission denied (publickey).\r\n", "probe-write-failed"),
        (b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\r\nHost key verification failed.\r\n", "host-key-conflict"),
        (b"command-line line 0: Bad configuration option: foo", "config-error"),
        (b"Unable to negotiate with 127.0.0.1: no matching host key type found.", "negotiation"),
        (b"kex_exchange_identification: Connection closed by remote host", "closed"),
        (b"ssh: connect to host 127.0.0.1 port 22: Connection refused", "refused"),
        (b"ssh: connect to host 127.0.0.1 port 22: Operation timed out", "timeout"),
        (b"some unexpected private STDERR_PRIVATE text", "other"),
    ]
    for raw, expected in cases:
        assert ssh_transport.stderr_kind(raw) == expected


def test_real_openssh_pin_handles_uppercase_endpoint_special_paths_and_bundled_runtime(tmp_path, monkeypatch):
    import shutil
    import sys
    from pathlib import Path
    from bettercolab_backend import runtime_tools, ssh_transport

    bundled = _find_bundled_ssh_for_test()
    sys_ssh = shutil.which("ssh")
    candidates = []
    if bundled is not None:
        candidates.append(("bundled", bundled))
    if sys_ssh is not None:
        candidates.append(("system", Path(sys_ssh)))
    if not candidates:
        pytest.skip("OpenSSH client not installed")

    host_priv, host_blob, expected_b64 = _make_real_ed25519_host_key()
    mixed_rt = mod.Runtime("m-s-AbC123XyZ", "https://fixture.prod.colab.dev", "TOKEN_NEVER_ECHO", "L4", "L4")

    async def run():
        for label, exe_path in candidates:
            # Verify frozen runtime_tools resolution when bundled ssh.exe is available.
            if label == "bundled":
                monkeypatch.setattr(sys, "frozen", True, raising=False)
                monkeypatch.setattr(sys, "executable", str(exe_path.parent.parent / "bettercolab-backend.exe"))
                assert Path(runtime_tools.required("ssh")) == exe_path
            else:
                monkeypatch.setattr(sys, "frozen", False, raising=False)
                monkeypatch.setattr(runtime_tools, "required", lambda name, _p=str(exe_path): _p if name == "ssh" else name)

            state_dir = tmp_path / f"测试 dir %d {label}"
            async with subject(state_dir) as (p, logs), ws_fixture(
                monkeypatch, _make_real_ssh_ws_handler(host_priv, host_blob, prepend_ignore=True)
            ):
                alias, known_path = await p._known_hosts(mixed_rt, PUBLIC)
                assert alias == "bettercolab-m-s-abc123xyz"
                assert known_path.read_text("ascii").split() == [alias, "ssh-ed25519", expected_b64]
                assert not list((state_dir / "ssh").glob(".probe-*"))
                assert any("probe=ok" in line and "stderr=auth-none-rejected" in line for line in logs)
                assert any("hostkeys=ssh-ed25519" in line for line in logs)
                check_private(*logs)

                # Verify real OpenSSH rejects a mismatched host key under StrictHostKeyChecking=yes.
                other_priv, other_blob, _ = _make_real_ed25519_host_key()
                async with ws_fixture(monkeypatch, _make_real_ssh_ws_handler(other_priv, other_blob)):
                    relay = await p._relay(mixed_rt, PUBLIC)
                    port = p._server_port(relay)
                    proc = await asyncio.create_subprocess_exec(
                        str(exe_path), "-F", "none", "-T", "-p", str(port),
                        "-o", "StrictHostKeyChecking=yes", "-o", "CheckHostIP=no",
                        "-o", "ControlMaster=no", "-o", "ControlPath=none",
                        "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                        "-o", "PreferredAuthentications=none",
                        "-o", f"KexAlgorithms={ssh_transport.SAFE_KEX_ALGORITHMS}",
                        "-o", "HostKeyAlgorithms=ssh-ed25519",
                        "-o", f"HostKeyAlias={alias}",
                        "-o", f'UserKnownHostsFile="{ssh_transport._quote_ssh_option_path(known_path)}"',
                        "-o", "GlobalKnownHostsFile=none",
                        "root@127.0.0.1", "exit 0",
                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        **({"creationflags": 0x08000000} if sys.platform == "win32" else {}),
                    )
                    _, err = await asyncio.wait_for(proc.communicate(), 10)
                    relay.close()
                    await relay.wait_closed()
                    assert proc.returncode == 255
                    assert ssh_transport.stderr_kind(err) == "host-key-conflict"

    asyncio.run(run())


def test_pin_reports_unwritable_probe_write_failure_and_host_key_conflict(tmp_path, monkeypatch):
    from pathlib import Path
    from bettercolab_backend import ssh_transport

    # 1. Pre-flight unwritable probe directory fails fast without launching ssh.
    async def run_unwritable():
        launched = []

        async def should_not_spawn(*args, **kwargs):
            launched.append(args)
            raise AssertionError("ssh should not launch when probe dir is unwritable")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", should_not_spawn)
        async with subject(tmp_path) as (p, logs), ws_fixture(monkeypatch, banner_remote):
            blocked = tmp_path / "ssh" / "not-a-dir"
            blocked.write_text("file", encoding="ascii")
            relay = await p._relay(RT, PUBLIC)
            with pytest.raises(ProviderError) as exc:
                await ssh_transport.pin_host_key(relay, alias="bettercolab-fixture", probe_path=blocked / ".probe.kh")
            diag = str(exc.value)
            assert "pin=probe-unwritable" in diag and "probe=unwritable" in diag
            assert not launched and not p._relay_tasks
            check_private(diag, *logs)

    asyncio.run(run_unwritable())

    # 2. Subprocess stderr classifications: probe-write-failed, host-key-conflict, alias-mismatch, empty.
    async def run_classified():
        for case, err_bytes, probe_content, expect_pin, expect_probe, expect_stderr in (
            (
                "write-fail",
                b"Failed to add the host to the list of known hosts (C:/secret).\r\nPermission denied (publickey).\r\n",
                None,
                "probe-write-failed",
                "missing",
                "probe-write-failed",
            ),
            (
                "conflict",
                b"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\r\nHost key verification failed.\r\n",
                None,
                "host-key-conflict",
                "missing",
                "host-key-conflict",
            ),
            (
                "alias-mismatch",
                b"root@127.0.0.1: Permission denied (publickey).\r\n",
                f"other-host ssh-ed25519 {key(1)}\n",
                "parse-failed",
                "alias-mismatch",
                "auth-none-rejected",
            ),
            (
                "empty-file",
                b"root@127.0.0.1: Permission denied (publickey).\r\n",
                "",
                "no-key",
                "empty",
                "auth-none-rejected",
            ),
        ):
            async with subject(tmp_path / case) as (p, logs), ws_fixture(monkeypatch, banner_remote):
                class FakeProc:
                    returncode = None

                    def __init__(self, port, target):
                        self.port, self.target = port, target

                    async def communicate(self):
                        r, w = await asyncio.open_connection("127.0.0.1", self.port)
                        try:
                            await asyncio.wait_for(r.read(), 2)
                        finally:
                            w.close()
                            await w.wait_closed()
                        if probe_content is not None:
                            self.target.write_text(probe_content, encoding="ascii")
                        self.returncode = 255
                        return b"", err_bytes

                    def kill(self):
                        self.returncode = -9

                    async def wait(self):
                        return self.returncode

                async def spawn(exe, *args, **kwargs):
                    ukh = next(a.split("=", 1)[1].strip('"') for a in args if isinstance(a, str) and a.startswith("UserKnownHostsFile="))
                    return FakeProc(int(args[args.index("-p") + 1]), Path(ukh))

                monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
                with pytest.raises(ProviderError) as exc:
                    await p._known_hosts(RT, PUBLIC)
                diag = str(exc.value)
                assert f"pin={expect_pin}" in diag, (case, diag)
                assert f"probe={expect_probe}" in diag, (case, diag)
                assert f"stderr={expect_stderr}" in diag, (case, diag)
                assert not list((tmp_path / case / "ssh").glob(".probe-*"))
                assert not p._relay_tasks
                check_private(diag, *logs)

    asyncio.run(run_classified())


def test_probe_forward_retries_only_transient_and_never_switches_gpu(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    async def run():
        # 1. Transient network error retries once in-place on the same instance and succeeds.
        async with subject(tmp_path / "transient") as (p, logs):
            p._runtime = RT
            calls = []

            async def flaky():
                calls.append(1)
                if len(calls) == 1:
                    raise ProviderError("SSH 主机密钥确认期间通道中断。[ws=closed http=101 pin=network-error probe=missing rc=255 keys=0 stderr=closed]")

            p._probe_forward_once = flaky
            await p._probe_forward()
            assert len(calls) == 2

        # 2. Deterministic failures (host-key-conflict, probe-unwritable, parse-failed, 429) must NOT retry.
        for err_msg in (
            "远端主机身份密钥发生冲突。[ws=local-eof http=101 pin=host-key-conflict probe=missing rc=255 keys=0 stderr=host-key-conflict]",
            "无法创建探测文件。[ws=not-opened http=- pin=probe-unwritable probe=unwritable rc=- keys=0 stderr=none]",
            "格式未通过。[ws=local-eof http=101 pin=parse-failed probe=alias-mismatch rc=255 keys=0 stderr=auth-none-rejected]",
            "限流。[ws=rejected http=429 pin=rate-limited probe=missing rc=255 keys=0 stderr=other]",
        ):
            async with subject(tmp_path / "noretry") as (p, _):
                p._runtime = RT
                calls = []

                async def fail_once():
                    calls.append(1)
                    raise ProviderError(err_msg)

                p._probe_forward_once = fail_once
                with pytest.raises(ProviderError):
                    await p._probe_forward()
                assert len(calls) == 1, err_msg

    asyncio.run(run())


def test_connect_pin_failure_releases_only_owned_instance_without_switching_card(tmp_path, monkeypatch):
    async def run():
        alloc_calls = []
        release_calls = []

        async with subject(tmp_path) as (p, logs):
            class FakeAuth:
                ready = True
                drive_mounted = False

            p.auth = FakeAuth()
            monkeypatch.setattr("bettercolab_backend.provider.runtime_tools.executable", lambda name: name)

            async def fake_preflight(gpu):
                return None

            async def fake_allocate(gpu, high_mem):
                alloc_calls.append((gpu, high_mem))
                p._owned_endpoint = RT.endpoint
                return RT

            async def fake_stats():
                return {"gpuName": "NVIDIA L4", "vramTotalGb": 24.0}

            async def fake_mount(confirmation=None):
                p.auth.drive_mounted = True

            async def fake_probe():
                raise ProviderError("远端主机身份密钥发生冲突。[ws=local-eof http=101 pin=host-key-conflict probe=missing rc=255 keys=0 stderr=host-key-conflict]")

            async def fake_release(endpoint):
                release_calls.append(endpoint)

            monkeypatch.setattr(p, "_preflight", fake_preflight)
            monkeypatch.setattr(p, "_allocate", fake_allocate)
            monkeypatch.setattr(p, "_wait_first_stats", fake_stats)
            monkeypatch.setattr(p, "_mount", fake_mount)
            monkeypatch.setattr(p, "_probe_forward", fake_probe)
            monkeypatch.setattr(p, "_release_endpoint", fake_release)

            with pytest.raises(ProviderError, match="pin=host-key-conflict"):
                await p.connect("L4", False)

            assert alloc_calls == [("L4", False)]
            assert release_calls == [RT.endpoint]
            assert p._runtime is None and p._owned_endpoint is None
            check_private(*logs)

    asyncio.run(run())
