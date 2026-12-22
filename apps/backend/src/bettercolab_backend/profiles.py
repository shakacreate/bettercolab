"""Explicitly named accounts. Neither keys nor Google records leave the OS vault."""
import asyncio
import json
import re
import secrets
from typing import Literal

from pydantic import Field, SecretStr

from .cloud import Discovery
from .models import WireModel


class AccountRequest(WireModel):
    action: Literal["list", "save", "select", "remove", "addGoogle"]
    provider: Literal["google", "runpod", "vast"] = "google"
    label: str = Field(default="", max_length=20)
    accountId: str = Field(default="", max_length=32)
    apiKey: SecretStr | None = Field(default=None, max_length=512)


class Profiles:
    def __init__(self):
        self.lock = asyncio.Lock()

    async def _vault(self, key, *args):
        import keyring
        fn = keyring.get_password if not args else keyring.delete_password if args == (None,) else keyring.set_password
        try:
            return await asyncio.to_thread(fn, "BetterColab.profile." + key, "account",
                                           *(args if args != (None,) else ()))
        except Exception:
            raise RuntimeError("无法访问系统凭据库，请检查是否已解锁。") from None

    async def index(self):
        return json.loads(await self._vault("index") or "[]")

    async def write(self, rows):
        await self._vault("index", json.dumps(rows, ensure_ascii=False, separators=(",", ":")))

    async def process(self, req, auth, cloud):
        rows = await self.index()
        response = {"accounts": rows}
        if req.action == "list":
            return response
        if req.action == "save":
            label = req.label.strip()
            if not label or len(rows) >= 8 or any(x["label"] == label and x["provider"] == req.provider for x in rows):
                raise ValueError("请填写同平台未使用的名称，最多保存 8 个账号。")
            if req.provider == "google":
                if not (await auth.status())["authenticated"]:
                    raise ValueError("请先登录 Google。")
                value = await asyncio.to_thread(auth._store.get)
                if not value:
                    raise ValueError("没有可保存的 Google 登录。")
            else:
                value = req.apiKey.get_secret_value() if req.apiKey else ""
                if not re.fullmatch(r"[!-~]+", value):
                    raise ValueError("请填写平台 API Key。")
            key = secrets.token_hex(16)
            await self._vault(key, value)
            rows.append(dict(id=key, provider=req.provider, label=label))
            try:
                await self.write(rows)
            except Exception:
                await self._vault(key, None)
                raise
            return response
        if req.action == "addGoogle":
            if req.provider != "google":
                raise ValueError("请选择 Google。")
            await auth.switch_profile(None)
            return response
        row = next((x for x in rows if x["id"] == req.accountId and x["provider"] == req.provider), None)
        if not row:
            raise ValueError("未找到该平台的已保存账号。")
        value = await self._vault(row["id"])
        if req.action == "remove":
            if value:
                await self._vault(row["id"], None)
            rows.remove(row)
            await self.write(rows)
            cloud.targets.clear()
        elif not value:
            raise ValueError("凭据已失效，请重新保存。")
        elif req.provider == "google":
            await auth.switch_profile(value)
        else:
            response.update(await cloud.discover(Discovery(provider=req.provider, apiKey=value)))
        return response
