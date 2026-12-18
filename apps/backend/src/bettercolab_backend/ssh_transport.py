"""First-party SSH-over-WSS transport. Diagnostics contain only enums and numbers.

Wire contract: googlecolab/google-colab-cli v0.8.1, commands/ssh.py
(_build_ws_url, _connect_websocket, proxy_mode). Unlike the CLI, we pin the
server's Ed25519 host key for the lifetime of this one assigned runtime.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import suppress
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import socket
import ssl
import time
from urllib.parse import urlencode, urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import (
    ConnectionClosed, InvalidProxyStatus, InvalidStatus, ProxyError, WebSocketException,
)

from .auth import ProviderError
from .network import ws_proxy

WS_OPEN_TIMEOUT = 15
KEYSCAN_TIMEOUT = 35
KEYSCAN_PROCESS_TIMEOUT = 40
SSH_CONNECT_TIMEOUT = 35
FORWARD_READY_TIMEOUT = 40
SAFE_KEX_ALGORITHMS = (
    "curve25519-sha256,curve25519-sha256@libssh.org,"
    "ecdh-sha2-nistp256,ecdh-sha2-nistp384,ecdh-sha2-nistp521,"
    "diffie-hellman-group16-sha512,diffie-hellman-group14-sha256"
)
PIN_HOST_KEY_ALGORITHMS = (
    "ssh-ed25519,ecdsa-sha2-nistp256,ecdsa-sha2-nistp384,"
    "ecdsa-sha2-nistp521,rsa-sha2-512,rsa-sha2-256"
)
_KEX_SNIFF_LIMIT = 8192
_SAFE_HOSTKEY_ALGS = (
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "rsa-sha2-512",
    "rsa-sha2-256",
    "ssh-rsa",
)
_ECDSA_SPECS = {
    b"ecdsa-sha2-nistp256": (b"nistp256", 65),
    b"ecdsa-sha2-nistp384": (b"nistp384", 97),
    b"ecdsa-sha2-nistp521": (b"nistp521", 133),
}

# websockets DEBUG traces can include the runtime token, public key and frames.
# Use our own metadata-only diagnostics even if an embedding app enables DEBUG.
_WIRE_LOG = logging.Logger("bettercolab.ssh.wire")
_WIRE_LOG.disabled = True


class _DirectConnect(connect):
    """Never follow a redirect carrying an assignment's query or SSH key."""
    def process_redirect(self, exc):
        return exc


@dataclass(slots=True)
class Trace:
    started: float = field(default_factory=time.monotonic)
    ws: str = "not-opened"
    http: int | None = None
    frame: str = "none"
    up: int = 0
    down: int = 0
    close: int | None = None
    open_ms: int | None = None
    first_ms: int | None = None
    peer_hostkeys: tuple[str, ...] = ()

    def elapsed(self):
        return max(0, int((time.monotonic() - self.started) * 1000))

    def summary(self):
        def num(n):
            return n if type(n) is int else "-"
        base = (f"ws={self.ws} http={num(self.http)} frame={self.frame} up={self.up} down={self.down} "
                f"close={num(self.close)} open_ms={num(self.open_ms)} first_ms={num(self.first_ms)} "
                f"elapsed_ms={self.elapsed()}")
        if self.peer_hostkeys:
            return f"{base} hostkeys={','.join(self.peer_hostkeys)}"
        return base

    def failed(self, exc):
        if isinstance(exc, (InvalidProxyStatus, InvalidStatus)):
            self.ws = "proxy-rejected" if isinstance(exc, InvalidProxyStatus) else "rejected"
            n = getattr(exc.response, "status_code", None)
            self.http = n if type(n) is int and 100 <= n <= 599 else None
        elif isinstance(exc, TimeoutError):
            self.ws = "timeout"
        elif isinstance(exc, ssl.SSLError):
            self.ws = "tls"
        elif isinstance(exc, socket.gaierror):
            self.ws = "dns"
        elif isinstance(exc, (ProxyError, ValueError)):
            self.ws = "proxy-or-config"
        elif isinstance(exc, ConnectionClosed):
            self.ws = "closed"
            self.note_close(getattr(exc.rcvd, "code", None))
        elif isinstance(exc, OSError):
            self.ws = "network"
        else:
            self.ws = "protocol"

    def note_close(self, code):
        if isinstance(code, int) and not isinstance(code, bool) and 1000 <= code < 5000:
            self.close = int(code)

    def hint(self):
        if self.ws == "proxy-rejected":
            return "代理未允许 WebSocket 升级。"
        if self.ws == "rejected":
            return {
                400: "Google 拒绝 SSH 握手参数或公钥。",
                401: "Google 拒绝实例令牌，请核对该实例是否仍有效。",
                403: "Google 拒绝此实例的 SSH 权限。",
                404: "此实例未提供 Google SSH 端点。",
                429: "Google 限制 SSH 连接数或请求频率；未关闭任何其他会话。",
                502: "Google 未能接通实例 SSH 服务。",
            }.get(self.http, "Google 未接受 SSH WebSocket 升级。")
        if self.ws in {"timeout", "network", "dns", "tls", "proxy-or-config"}:
            return "SSH WebSocket 连接失败，请核对网络和代理。"
        if self.frame == "none":
            return "SSH 通道未收到服务端数据帧。"
        return ""


class Relay:
    """Own the loopback listener *and* its accepted bridge clients."""
    def __init__(self, trace, tasks):
        self.trace = trace
        self._tasks = tasks
        self._clients = set()
        self._closed = False

    @property
    def sockets(self):
        return self._server.sockets

    def close(self):
        self._closed = True
        self._server.close()
        for t in tuple(self._clients):
            t.cancel()

    async def wait_closed(self):
        if self._clients:
            await asyncio.gather(*tuple(self._clients), return_exceptions=True)
        await self._server.wait_closed()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.close()
        await self.wait_closed()

    @classmethod
    async def start(cls, *, runtime, public_key, mode, agent, factory, proxy_setting, live, tasks, trace=None):
        trace = trace or Trace()
        obj = cls(trace, tasks)
        # All production runtime origins are validated against Google's allowlist
        # by the allocation + token-refresh paths. No user endpoint is accepted.
        params = urlencode([("colab-runtime-proxy-token", runtime.proxy_token),
                            ("colab-client-agent", agent), ("colab-client-agent", "ssh-mode-" + mode)])
        url = f"wss://{urlsplit(runtime.origin).hostname}/colab/ssh?{params}"
        factory = _DirectConnect if factory is connect else factory
        # The CLI uses websocket-client suppress_origin=True and doesn't request
        # permessage-deflate; websockets spells the equivalent options this way.
        async def bridge(reader, writer):
            ws = None
            trace.ws = "opening"
            try:
                async with factory(url, origin=None, compression=None,
                                   additional_headers={"X-Colab-Ssh-Pubkey": public_key, "X-Colab-Client-Agent": agent},
                                   proxy=ws_proxy(url, proxy_setting()), open_timeout=WS_OPEN_TIMEOUT,
                                   close_timeout=2, ping_interval=20, ping_timeout=30,
                                   max_size=1024 * 1024, logger=_WIRE_LOG) as ws:
                    trace.ws, trace.http, trace.open_ms = "open", 101, trace.elapsed()

                    async def upload():
                        while data := await reader.read(65536):
                            await ws.send(data)
                            trace.up += len(data)

                    async def download():
                        sniff = bytearray()
                        sniff_done = False
                        async for message in ws:
                            if isinstance(message, bytes):
                                kind, data = "binary", message
                            elif isinstance(message, str):
                                kind, data = "text", message.encode("utf-8")
                            else:
                                raise WebSocketException("unexpected data frame")
                            if trace.frame == "none":
                                trace.frame, trace.first_ms = kind, trace.elapsed()
                            if not sniff_done and data:
                                sniff.extend(data[: _KEX_SNIFF_LIMIT - len(sniff)])
                                hostkeys = _parse_kexinit_hostkeys(bytes(sniff))
                                if hostkeys is not None:
                                    trace.peer_hostkeys = hostkeys
                                    sniff_done = True
                                elif len(sniff) >= _KEX_SNIFF_LIMIT:
                                    sniff_done = True
                            writer.write(data)
                            await writer.drain()
                            trace.down += len(data)

                    a, b = asyncio.create_task(upload()), asyncio.create_task(download())
                    try:
                        done, _ = await asyncio.wait({a, b}, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()  # classify, do not lose the first I/O exception
                        trace.ws = "peer-eof" if b in done else "local-eof"
                    finally:
                        for task in (a, b):
                            task.cancel()
                        await asyncio.gather(a, b, return_exceptions=True)
            except asyncio.CancelledError:
                if trace.ws in {"open", "opening"}:
                    trace.ws = "stopped"
                raise
            except Exception as exc:
                # Unknown third-party failures must not leak via the loop's
                # unhandled-exception logger (URLs may include the runtime token).
                trace.failed(exc)
            finally:
                if ws is not None:
                    trace.note_close(getattr(ws, "close_code", None))
                writer.close()

        def accept(reader, writer):
            if obj._closed or obj._clients or not live():
                writer.close()
                return
            task = asyncio.create_task(bridge(reader, writer))
            tasks.add(task)
            obj._clients.add(task)
            def finish(t):
                # Also closes when cancelled before its coroutine ever starts.
                writer.close()
                obj._clients.discard(t)
                tasks.discard(t)
            task.add_done_callback(finish)

        obj._server = await asyncio.start_server(accept, "127.0.0.1", 0, limit=131072)
        return obj


def _read_ssh_string(blob: bytes, pos: int) -> tuple[bytes, int] | None:
    if pos + 4 > len(blob):
        return None
    size = int.from_bytes(blob[pos : pos + 4], "big")
    end = pos + 4 + size
    if end > len(blob):
        return None
    return blob[pos + 4 : end], end


def _parse_kexinit_hostkeys(buf: bytes) -> tuple[str, ...] | None:
    """只读解析 SSH_MSG_KEXINIT 的 server_host_key_algorithms 并严格按白名单过滤。"""
    pos = 0
    while True:
        nl = buf.find(b"\n", pos)
        if nl == -1:
            return None
        line = buf[pos:nl]
        pos = nl + 1
        if line.startswith(b"SSH-"):
            break
    if pos + 5 > len(buf):
        return None
    pkt_len = int.from_bytes(buf[pos : pos + 4], "big")
    if not 2 <= pkt_len <= 65536 or pos + 4 + pkt_len > len(buf):
        return None
    pad_len = buf[pos + 4]
    if pad_len >= pkt_len:
        return None
    payload = buf[pos + 5 : pos + 4 + pkt_len - pad_len]
    if len(payload) < 17 or payload[0] != 20:
        return None
    kex_parsed = _read_ssh_string(payload, 17)
    if kex_parsed is None:
        return None
    hostkey_parsed = _read_ssh_string(payload, kex_parsed[1])
    if hostkey_parsed is None:
        return None
    try:
        raw_names = hostkey_parsed[0].decode("ascii").split(",")
    except UnicodeDecodeError:
        return None
    allowed: list[str] = []
    for name in raw_names:
        if name in _SAFE_HOSTKEY_ALGS and name not in allowed:
            allowed.append(name)
    return tuple(allowed)


def _valid_host_key_entry(algo_bytes: bytes, blob_b64: bytes, scan_type: str = "any") -> tuple[str, str] | None:
    if not blob_b64 or len(blob_b64) > 2048:
        return None
    try:
        blob = base64.b64decode(blob_b64, validate=True)
    except (ValueError, binascii.Error):
        return None
    if scan_type in ("any", "ed25519") and algo_bytes == b"ssh-ed25519":
        if (len(blob_b64) == 68 and len(blob) == 51
                and blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20")):
            return "ssh-ed25519", base64.b64encode(blob).decode("ascii")
        return None
    if scan_type in ("any", "ecdsa") and algo_bytes in _ECDSA_SPECS:
        expected_curve, expected_q_len = _ECDSA_SPECS[algo_bytes]
        p1 = _read_ssh_string(blob, 0)
        p2 = _read_ssh_string(blob, p1[1]) if p1 else None
        p3 = _read_ssh_string(blob, p2[1]) if p2 else None
        if (p1 and p2 and p3 and p3[1] == len(blob) and p1[0] == algo_bytes
                and p2[0] == expected_curve and len(p3[0]) == expected_q_len and p3[0][0] == 0x04):
            return algo_bytes.decode("ascii"), base64.b64encode(blob).decode("ascii")
        return None
    if scan_type in ("any", "rsa") and algo_bytes == b"ssh-rsa":
        p1 = _read_ssh_string(blob, 0)
        p2 = _read_ssh_string(blob, p1[1]) if p1 else None
        p3 = _read_ssh_string(blob, p2[1]) if p2 else None
        if not (p1 and p2 and p3 and p3[1] == len(blob) and p1[0] == b"ssh-rsa"):
            return None
        e_bytes, n_bytes = p2[0], p3[0]
        if not 1 <= len(e_bytes) <= 8 or not n_bytes:
            return None
        e = int.from_bytes(e_bytes, "big")
        n = int.from_bytes(n_bytes, "big")
        if e < 3 or (e & 1) == 0 or n.bit_length() < 2048:
            return None
        return "ssh-rsa", base64.b64encode(blob).decode("ascii")
    return None


def host_key_entries(
    content: bytes, expected_hosts: set[bytes] | int, *, scan_type: str = "any"
) -> set[tuple[str, str]]:
    """Only actual validated SSH host key blobs attributed to this exact scanned peer."""
    entries: set[tuple[str, str]] = set()
    allowed_hosts = (
        {f"[127.0.0.1]:{expected_hosts}".encode("ascii")}
        if isinstance(expected_hosts, int)
        else set(expected_hosts)
    )
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith(b"#"):
            continue
        parts = line.split()
        if len(parts) != 3 or parts[0] not in allowed_hosts:
            continue
        item = _valid_host_key_entry(parts[1], parts[2], scan_type)
        if item is not None:
            entries.add(item)
    return entries


def host_keys(stdout: bytes, port: int):
    """Compat helper: Ed25519 SSH blobs attributed to this exact scanned peer."""
    return {blob_b64 for algo, blob_b64 in host_key_entries(stdout, port, scan_type="ed25519")}


def _ssh_host_key_algorithms(key_algo: str, peer_hostkeys: tuple[str, ...]) -> str:
    if key_algo == "ssh-ed25519" or key_algo.startswith("ecdsa-sha2-"):
        return key_algo
    if key_algo == "ssh-rsa":
        rsa_sha2 = [alg for alg in ("rsa-sha2-512", "rsa-sha2-256") if alg in peer_hostkeys]
        if rsa_sha2:
            return ",".join(rsa_sha2)
        if "ssh-rsa" in peer_hostkeys:
            return "rsa-sha2-512,rsa-sha2-256,ssh-rsa"
        return "rsa-sha2-512,rsa-sha2-256"
    return key_algo


def stderr_kind(stderr):
    # The process, peer or proxy can place sensitive text on stderr. Never
    # render it; match known patterns only. No retry/downgrade based on it.
    data = (stderr or b"")[:16384].lower()
    for key, marks in (
        ("negotiation", (b"no matching", b"no match", b"unsupported", b"key type mismatch",
                         b"key exchange", b"no hostkey alg", b"unable to negotiate")),
        ("timeout", (b"timed out", b"timeout")),
        ("refused", (b"connection refused",)),
        ("closed", (b"connection closed", b"connection reset")),
    ):
        if any(m in data for m in marks):
            return key
    return "other" if data.strip() else "none"


async def pin_host_key(relay, *, alias: str, probe_path: Path):
    """通过本机 ssh.exe + 显式安全 KexAlgorithms 首次固定主机密钥，规避 Win32-OpenSSH 9.5p2 ssh-keyscan Bug。"""
    port = relay.sockets[0].getsockname()[1]
    trace = relay.trace
    proc = None
    result, rc, stderr, entries = "launch-error", None, b"", set()
    expected_hosts = {alias.encode("ascii"), f"[{alias}]:{port}".encode("ascii")}
    probe_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    probe_path.unlink(missing_ok=True)
    args = [
        "ssh", "-F", "none", "-T", "-p", str(port),
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "HashKnownHosts=no",
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "PreferredAuthentications=none",
        "-o", f"ConnectTimeout={KEYSCAN_TIMEOUT}",
        "-o", f"KexAlgorithms={SAFE_KEX_ALGORITHMS}",
        "-o", f"HostKeyAlgorithms={PIN_HOST_KEY_ALGORITHMS}",
        "-o", f"HostKeyAlias={alias}",
        "-o", f'UserKnownHostsFile="{probe_path.as_posix()}"',
        "-o", f'GlobalKnownHostsFile="{os.devnull}"',
        "root@127.0.0.1", "exit 0",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **({"creationflags": 0x08000000} if os.name == "nt" else {}),
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), KEYSCAN_PROCESS_TIMEOUT)
            rc = proc.returncode
            content = probe_path.read_bytes() if probe_path.is_file() else b""
            entries = host_key_entries(content, expected_hosts, scan_type="any")
            if len(entries) == 1:
                result = "ok" if trace.down > 0 else "unconfirmed-relay"
            elif len(entries) > 1:
                result = "multiple-keys"
            elif rc not in (0, 255):
                result = "exit-error"
            else:
                result = "no-key"
        except TimeoutError:
            result = "timeout"
    except OSError:
        result = "launch-error"
    finally:
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        probe_path.unlink(missing_ok=True)
        relay.close()
        await relay.wait_closed()
    summary = (f"{trace.summary()} pin={result} rc={rc if type(rc) is int else '-'} "
               f"keys={len(entries)} stderr={stderr_kind(stderr)}")
    if result != "ok":
        label = {"launch-error": "无法运行本机 OpenSSH 客户端。", "timeout": "OpenSSH 主机密钥确认超时。",
                 "exit-error": "OpenSSH 主机密钥确认进程未能正常完成。", "no-key": "未收到有效的主机密钥。",
                 "unconfirmed-relay": "未通过 Google SSH 通道确认主机密钥。",
                 "multiple-keys": "收到多把不同的主机密钥，已拒绝连接。"}[result]
        raise ProviderError(f"{label}{trace.hint()} [{summary}]")
    key_algo, key_b64 = entries.pop()
    host_key_algos = _ssh_host_key_algorithms(key_algo, trace.peer_hostkeys)
    return key_algo, key_b64, host_key_algos, summary


async def scan_host_key(relay, *, alias: str = "bettercolab-scan", probe_path: Path | None = None, make_relay=None):
    import tempfile
    del make_relay  # 显式限定 KEX 算法后单次连接即可完成协商，不再需要重复建链扫描。
    target = probe_path or Path(tempfile.gettempdir()) / f".probe-{alias}-{os.getpid()}.known_hosts"
    return await pin_host_key(relay, alias=alias, probe_path=target)
    return await pin_host_key(relay, alias=alias, probe_path=target)
