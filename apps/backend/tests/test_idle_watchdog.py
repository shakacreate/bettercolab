"""Real watchdog with deterministic clock; no Google connection."""
import asyncio
from types import SimpleNamespace

from bettercolab_backend.colab_runtime import RuntimeManager
from conftest import Recorder


class RuntimeProvider:
    def __init__(self):
        self.calls = []

    async def connect(self, gpu_tier, high_mem):
        self.calls.append(("connect", gpu_tier, high_mem))
        return {"gpuTier": gpu_tier, "gpuName": "Tesla T4",
                "vramUsedGb": 1, "vramTotalGb": 16, "ramUsedGb": 2,
                "ramTotalGb": 12, "driveUsedGb": 3, "driveTotalGb": 30,
                "cuRemaining": 20, "cuBurnRatePerHour": 1}

    async def telemetry(self):
        self.calls.append(("telemetry",))
        return {
            "vramUsedGb": 1, "vramTotalGb": 16, "ramUsedGb": 2,
            "ramTotalGb": 12, "driveUsedGb": 3, "driveTotalGb": 30,
            "cuRemaining": 20, "cuBurnRatePerHour": 1,
        }

    async def disconnect(self):
        self.calls.append(("disconnect",))


def test_idle_watchdog_releases_instance():
    clock = [100.0]
    provider, hub = RuntimeProvider(), Recorder()
    config = SimpleNamespace(get=lambda: {"idleTimeoutMinutes": 30})

    async def check():
        manager = RuntimeManager(provider, config, hub, clock=lambda: clock[0])
        await manager.connect("T4", False)
        clock[0] = 1899.0
        await manager.sample_once()
        assert ("disconnect",) not in provider.calls
        ticks = [payload for kind, payload in hub.events if kind == "telemetry.tick"]
        assert ticks and ticks[-1]["idleRemainingSeconds"] == 1
        clock[0] = 1901.0
        await manager.sample_once()
        assert provider.calls.count(("disconnect",)) == 1
        status = await manager.status()
        assert (status["state"] if isinstance(status, dict) else status.state) == "disconnected"
        assert any(level == "WARN" and ("idle" in msg.lower() or "闲置" in msg)
                   for level, _, msg in hub.logs)
        await manager.sample_once()
        assert provider.calls.count(("disconnect",)) == 1

    asyncio.run(check())
