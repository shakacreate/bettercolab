import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from bettercolab_backend.deployer import Deployer, build_install_script
from bettercolab_backend.ws_hub import EventHub


def test_history_only_codes(tmp_path):
    hub = EventHub()
    hub.restore_failures(tmp_path)
    for i in range(35):
        asyncio.run(hub.log("ERROR", "pipeline", "deploy: no space left on device PRIVATE_INPUT"))
    saved = (tmp_path / "failure-codes.json").read_text()
    assert "PRIVATE" not in saved and saved.count("DISK") == 32
    second = EventHub()
    second.restore_failures(tmp_path)
    assert len(second.logs()) == 32 and "[DISK]" in second.logs()[0]["message"]
    second.clear_log_cache()
    assert not (tmp_path / "failure-codes.json").exists()


def test_install_reports_reason_no_automatic_replay(models):
    model = models[0][0]
    variant = model["variants"][0]
    script = build_install_script(model, variant)
    assert "http.followRedirects=false" in script and "--timeout=120" in script
    async def execute(code, **options):
        await options["on_line"]("ERROR: No matching distribution found for package")
        raise RuntimeError("remote error")
    provider = SimpleNamespace(run=AsyncMock(side_effect=execute))
    deployer = Deployer(SimpleNamespace(provider=provider), EventHub())
    with pytest.raises(RuntimeError, match="WHEEL"):
        asyncio.run(deployer.install(model, variant, skip_pre_scan=True))
    assert provider.run.await_count == 1 and deployer.phase == "BLOCKED"
