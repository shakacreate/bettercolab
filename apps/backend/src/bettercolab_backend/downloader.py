"""Cloud-side HTTPS streaming worker. No client-side weights or unsigned shell commands."""
import hashlib
import http.client
import ipaddress
import math
import os
import socket
import threading
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

# The deployment adapter bundles this module with weight_verifier in a single
# remote Python namespace. Direct imports use exactly the same implementations.
if __package__:
    from .weight_verifier import _digest_matches, _paths, _regular_size, _sidecars, record_verified_file


def _check_url(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username is not None or not parts.hostname:
        raise ValueError("only public HTTPS downloads are supported")
    for addr in socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(addr[4][0]).is_global:
            raise ValueError("invalid download host")


class _PublicConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Resolve again when opening the socket and connect only to the checked
        # numeric address. TLS still verifies the URL hostname, including SNI.
        self._create_connection = self._dial

    @staticmethod
    def _dial(address, timeout, source_address):
        err = None
        for info in socket.getaddrinfo(*address, type=socket.SOCK_STREAM):
            host, port = info[4][:2]
            if not ipaddress.ip_address(host).is_global:
                raise ValueError("non-public download address")
            try:
                return socket.create_connection((host, port), timeout, source_address)
            except OSError as exc:
                err = exc
        raise err or OSError("no public address found for download")


class _PublicHTTPS(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicConnection, req, context=self._context)


class _PublicRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(request, timeout):
    _check_url(request.full_url)
    return build_opener(ProxyHandler({}), _PublicRedirects(), _PublicHTTPS()).open(request, timeout=timeout)


class _Meter:
    """Send half-second ticks even while network reads block."""
    def __init__(self, manifest, variant, progress, total, complete):
        self.ids = {"modelId": manifest["id"], "variantId": variant["id"]}
        self.progress = progress
        self.total = total
        self.complete = complete
        self.received = 0
        self.lock = threading.Lock()

    def step(self, size, *, new_bytes=0):
        with self.lock:
            self.position = size
            self.received += new_bytes

    def _tick(self):
        with self.lock:
            current = self.position
            now = time.monotonic()
            rate = (self.received - self.previous) / max(0.001, now - self.since)
            self.previous = self.received
            self.since = now
            finished = self.complete + current
            update = dict(self.ids, currentFile=self.name,
                          filePercent=round(100 * current / self.size, 3),
                          overallPercent=round(100 * finished / self.total, 3),
                          speedMbps=round(rate * 8 / 1_000_000, 3))
            if rate or finished == self.total:
                update["etaSeconds"] = math.ceil((self.total - finished) / rate) if rate else 0
        self.progress(update)

    def start(self, spec, prefix):
        self.name, self.size = spec["filename"], spec["sizeBytes"]
        self.step(prefix)
        self.previous = self.received
        self.since = time.monotonic()
        self._tick()
        self.stop = threading.Event()

        def reporter():
            while not self.stop.wait(0.5):
                self._tick()

        self.thread = threading.Thread(target=reporter, daemon=True)
        self.thread.start()

    def finish(self, succeeded):
        self.stop.set()
        self.thread.join()
        if succeeded:
            self.step(self.size)
            self._tick()
            self.complete += self.size


def _stream(spec, part, start, opener, meter):
    expected = spec["sizeBytes"]
    headers = {"Accept-Encoding": "identity", "User-Agent": "BetterColab/1.0"}
    if start:
        headers["Range"] = f"bytes={start}-"
    with opener(Request(spec["downloadUrl"], headers=headers), timeout=60) as stream:
        if stream.status == 200:
            # The server ignored Range, so restart instead of appending full data.
            start = 0
        elif stream.status == 206:
            wanted = f"bytes {start}-{expected - 1}/{expected}"
            if stream.headers.get("Content-Range") != wanted:
                raise ValueError("unexpected Content-Range")
        else:
            raise ValueError("unexpected download status")
        length = stream.headers.get("Content-Length")
        if length is not None and int(length) != expected - start:
            raise ValueError("download Content-Length does not match manifest")
        if stream.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("compressed data is not suitable for byte range validation")
        position = start
        meter.step(position)
        digest = hashlib.sha256() if (start == 0 and "sha256" in spec) else None
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        flags |= os.O_APPEND if start else os.O_TRUNC
        fd = os.open(part, flags, 0o600)
        with os.fdopen(fd, "ab" if start else "wb") as sink:
            if os.fstat(fd).st_size != start:
                raise ValueError("download prefix changed during request")
            while chunk := stream.read(1 << 20):
                if position + len(chunk) > expected:
                    # Never let a failed, oversized transfer look complete on retry.
                    sink.truncate(start)
                    raise ValueError("oversized weight response")
                sink.write(chunk)
                if digest is not None:
                    digest.update(chunk)
                position += len(chunk)
                meter.step(position, new_bytes=len(chunk))
            sink.flush()
            os.fsync(fd)
    if _regular_size(part) != expected:
        raise ValueError("weight transfer interrupted; partial file preserved")
    return digest.hexdigest() if digest is not None else None


def _valid_digest(path, spec, computed):
    """全量从零写入时直接使用流式摘要，避免写盘后经 DriveFS 立即全量回读。"""
    if "sha256" not in spec:
        return True
    if computed is not None:
        return computed == spec["sha256"].lower()
    return _digest_matches(path, spec)


def _download_one(spec, path, meter, opener, *, on_verified=None):
    expected = spec["sizeBytes"]
    path.parent.mkdir(parents=True, exist_ok=True)
    part, tmp, side = _sidecars(path)
    actual = _regular_size(path)
    side_sizes = [_regular_size(candidate) for candidate in (part, tmp, side)]
    # A stale auxiliary file can be removed without a network request if the
    # final object is already valid. Do not trust preallocated aria2 data.
    if (actual == expected and (side_sizes[2] is None or "sha256" in spec)
            and _digest_matches(path, spec)):
        for candidate in (part, tmp, side):
            candidate.unlink(missing_ok=True)
        if on_verified is not None:
            on_verified(spec, path)
        meter.complete += expected
        return
    if side_sizes[2] is not None:
        part.unlink(missing_ok=True)
    # Never publish an invalid final object during a retry.
    path.unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)
    side.unlink(missing_ok=True)
    prefix = _regular_size(part) or 0
    if prefix > expected:
        part.unlink()
        prefix = 0
    meter.start(spec, prefix)
    ok = False
    try:
        computed = _stream(spec, part, prefix, opener, meter) if prefix != expected else None
        if not _valid_digest(part, spec, computed):
            part.unlink()
            if not prefix:
                raise ValueError("weight digest does not match manifest")
            # A stale prefix cannot be recovered with a range request.
            computed = _stream(spec, part, 0, opener, meter)
            if not _valid_digest(part, spec, computed):
                part.unlink()
                raise ValueError("weight digest does not match manifest")
        if _regular_size(part) != expected:
            raise ValueError("weight size changed before commit")
        os.replace(part, path)
        if on_verified is not None:
            on_verified(spec, path)
        ok = True
    finally:
        meter.finish(ok)


def download_weights(folder, manifest, variant, progress, opener=None, *, complete=0):
    """Execute only on the runtime. Verified siblings are not written or requested."""
    jobs = _paths(folder, variant)
    total = complete + sum(spec["sizeBytes"] for spec, _ in jobs)
    meter = _Meter(manifest, variant, progress, total, complete)
    on_verified = lambda spec, p: record_verified_file(folder, manifest, variant, spec, p)
    if str(folder) == "/content/BetterColab/fast-models" and len(jobs)>1:
        from concurrent.futures import ThreadPoolExecutor
        lock = threading.Lock()
        positions = {}
        def transfer(pair):
            spec,path = pair
            def report(event):
                with lock:
                    positions[str(path)] = spec["sizeBytes"] * event["filePercent"]/100
                    event["overallPercent"] = min(100,round(100*(complete+sum(positions.values()))/total,3))
                    event.pop("etaSeconds",None)
                    progress(event)
            def record(spec,path):
                with lock:
                    on_verified(spec,path)
            own = _Meter(manifest,variant,report,spec["sizeBytes"],0)
            _download_one(spec,path,own,opener or _open,on_verified=record)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(transfer,jobs))
    else:
        for spec, path in jobs:
            _download_one(spec, path, meter, opener or _open, on_verified=on_verified)
