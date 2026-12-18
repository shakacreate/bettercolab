"""Only external clients use this policy. Local HTTP/WS clients explicitly bypass proxies."""
from contextlib import asynccontextmanager
import ipaddress
import re
from urllib.parse import urlsplit

import httpx


def proxy_url(value):
    if not value:
        return ""
    try:
        if len(value) > 512 or not value.isascii() or any(ord(c) <= 32 or ord(c) >= 127 for c in value):
            raise ValueError
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.password is not None or url.path not in {"", "/"} or "?" in value
                or "#" in value or "\\" in value or url.port == 0 or url.netloc.endswith(":")):
            raise ValueError
        host = url.hostname
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", p) for p in host.split(".")):
                raise ValueError
        return value.rstrip("/")
    except (ValueError, TypeError, UnicodeError):
        raise ValueError("代理须为 HTTP(S) 地址和可选端口，不能含账号密码、路径或查询参数。") from None


def _loopback(url):
    host = urlsplit(url).hostname or ""
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def ws_proxy(url, configured):
    return None if _loopback(url) else proxy_url(configured) or True


class ExternalHttp:
    """One pool per active configuration. Retire an old pool only after its final request."""
    def __init__(self, timeout, proxy_setting):
        self.timeout = timeout
        self.proxy_setting = proxy_setting
        self.current = None
        self.pools = {}

    @asynccontextmanager
    async def _acquire(self):
        proxy = proxy_url(self.proxy_setting())
        if proxy not in self.pools:
            try:
                client = httpx.AsyncClient(timeout=self.timeout, follow_redirects=False,
                                           trust_env=not bool(proxy), proxy=proxy or None)
            except (ValueError, ImportError):
                raise ValueError("系统代理格式不受支持，请在设置中指定 HTTP(S) 代理。") from None
            self.pools[proxy] = [client, 0]
        rec = self.pools[proxy]
        rec[1] += 1
        self.current = proxy
        try:
            yield rec[0]
        finally:
            rec[1] -= 1
            for key, other in list(self.pools.items()):
                if key != self.current and other[1] == 0 and self.pools.get(key) is other:
                    del self.pools[key]
                    await other[0].aclose()

    async def request(self, method, url, **kwargs):
        if _loopback(url):
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False, trust_env=False) as direct:
                return await direct.request(method, url, **kwargs)
        async with self._acquire() as client:
            return await client.request(method, url, **kwargs)

    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request("POST", url, **kwargs)

    async def aclose(self):
        for rec in self.pools.values():
            await rec[0].aclose()
        self.pools.clear()
