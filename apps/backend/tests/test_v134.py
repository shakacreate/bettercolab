"""Offline regressions for the 1.3.4 candidate."""
import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from bettercolab_backend import deployer, engine_remote, panels
from bettercolab_backend.inference_engine import h3_trial, check_trial
from bettercolab_backend.service import BetterColabService, MaintenanceConflict
from conftest import CONTRACT_ROOT, Recorder


def model(key):
    data = json.loads((CONTRACT_ROOT / "shared/recipes/catalog.v1.json").read_text("utf8"))
    return next(m for m in data["models"] if m["id"] == key)


def test_cosy_lock_is_applied_to_isolated_python_only():
    m = model("cosyvoice-2")
    script = deployer.build_install_script(m, m["variants"][0])
    assert "uv venv --no-config --python 3.12" in script
    assert script.index("BC_COSY_PY") < script.index("numpy==1.26.4")
    assert script.count("#sha256=") == 2
    assert "--no-build-isolation" in script
    h3 = model("minimax-h3")
    assert "BC_COSY_PY" not in deployer.build_install_script(h3, h3["variants"][0])


def test_h3_opt_in_only():
    m = model("minimax-h3")
    state = {"gpuTier": "T4", "vramTotalGb": 15}
    cfg = {"experimentalT4H3": True}
    v = m["variants"][0]
    assert not h3_trial(m, v, state, {})
    assert h3_trial(m, v, state, cfg)
    assert not h3_trial(m, m["variants"][1], state, cfg)
    assert not h3_trial(m, v, dict(state, gpuTier="L4"), cfg)
    assert not h3_trial(m, v, dict(state, vramTotalGb=0), cfg)
    script = engine_remote.start("/content/bc", "abc", m, v, "/content/models", 8188, t4_trial=True)
    compile(script, "<remote>", "exec")
    assert "--lowvram" in script and "--cpu-vae" in script and "--disable-dynamic-vram" in script


@pytest.mark.parametrize("patch", [{"durationSec": 6}, {"resolution": "960x540"}, {"steps": 19}])
def test_trial_limits(patch):
    params = dict(durationSec=3, resolution="512x288", steps=16)
    check_trial("t2v", params, 1, False)
    with pytest.raises(ValueError):
        check_trial("t2v", params | patch, 1, False)
    with pytest.raises(ValueError):
        check_trial("i2v", params, 2, False)
    with pytest.raises(ValueError):
        check_trial("ref2v", params, 1, False)


def test_panel_already_verified_does_not_redownload():
    d = deployer.Deployer(None, Recorder())
    d._scan = AsyncMock(return_value={"passed": True})
    assert asyncio.run(d.download({}, {}, broadcast=False))["passed"]
    d._scan.assert_awaited_once()


def test_cancel_preparation_on_disconnect(monkeypatch):
    async def run():
        s = object.__new__(BetterColabService)
        s._operation_lock = asyncio.Lock()
        s.runtime = SimpleNamespace(status=AsyncMock(return_value={"state": "connected"}), _generation=1)
        s.hub = Recorder()
        s._checks = {}
        s.engine = SimpleNamespace(aclose=AsyncMock())
        s.jobs = SimpleNamespace()
        s._guard = lambda: None
        s._active = nullcontext
        s.panel = None
        started = asyncio.Event()

        async def hold(*args):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(panels, "prepare_comfy", hold)
        op = asyncio.create_task(panels.operate(s, None, panels.PanelRequest(action="open")))
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(s._on_disconnect(), 1)
        with pytest.raises(MaintenanceConflict):
            await op
        assert not s._operation_lock.locked() and s.panel_task is None and s.panel is None
        assert s.status()["overallStatus"] == "idle"

    asyncio.run(run())


def test_desktop_single_opener(monkeypatch):
    req = panels.PanelRequest(action="open", desktopOpen=True)
    panel = panels.Panel(req, 9311, 8)
    panel.busy = AsyncMock(return_value=False)
    s = SimpleNamespace(panel=None, _operation_lock=asyncio.Lock(), jobs=SimpleNamespace(),
                        runtime=SimpleNamespace(_generation=8, status=AsyncMock(return_value={"state":"connected"})),
                        _active=nullcontext, _guard=lambda: None)
    monkeypatch.setattr(panels, "prepare_comfy", AsyncMock(return_value=panel))
    monkeypatch.setattr(panels.webbrowser, "open", lambda _: pytest.fail("double open"))
    reply = asyncio.run(panels.operate(s, None, req))
    assert reply["port"] == 9311 and not reply["opened"]
