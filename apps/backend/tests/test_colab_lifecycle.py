"""Connection ownership, cancellation, and fast cached CU; no real credentials or compute."""
import asyncio
from types import SimpleNamespace

import pytest

from bettercolab_backend.auth import ProviderError
from bettercolab_backend.colab_runtime import RuntimeManager
from bettercolab_backend.ws_hub import EventHub


def runtime(provider):
    return RuntimeManager(provider, SimpleNamespace(get=lambda: {"idleTimeoutMinutes": 2}), EventHub())


class SlowAllocation:
    def __init__(self):
        self.ready = asyncio.Event()
        self.unblock = asyncio.Event()
        self.release_started = asyncio.Event()
        self.released = asyncio.Event()
        self.started = self.cu_reads = self.stops = 0
        self.owned = {"someone-elses-notebook"}
        self.fail_release = False

    def set_observers(self, *, progress, account):
        self.progress, self.account = progress, account

    async def account_cu(self):
        self.cu_reads += 1
        await asyncio.Future()

    async def connect(self, gpu, high_mem):
        self.started += 1
        await self.progress("正在核验计算单元。")
        await self.account((19.75, 1.0))
        self.ready.set()
        try:
            await self.unblock.wait()
        except asyncio.CancelledError:
            # Provider got an allocation response as cancel arrived.
            self.owned.add("ours")
            return {"cuRemaining": 999}
        raise ProviderError("已拒绝申请。")

    async def disconnect(self):
        self.stops += 1
        self.release_started.set()
        await self.released.wait()
        if self.fail_release:
            raise ProviderError("释放尚未确认。")
        self.owned.discard("ours")


@pytest.mark.parametrize("state", ["error", "connected"])
def test_desktop_stop_does_not_request_cloud_release(state):
    async def scenario():
        p = SlowAllocation()
        p.released.set()
        rm = runtime(p)
        rm._state = state
        await rm.stop(release=False)
        assert p.stops == 0
    asyncio.run(scenario())


def test_desktop_pipe_signals_only_on_eof():
    import os
    import threading
    from bettercolab_backend.main import _watch_desktop

    read_fd, write_fd = os.pipe()
    server = SimpleNamespace(should_exit=False)
    thread = threading.Thread(target=_watch_desktop, args=(read_fd, server), daemon=True)
    try:
        thread.start()
        os.write(write_fd, b"test")
        thread.join(.05)
        assert thread.is_alive() and not server.should_exit
    finally:
        os.close(write_fd)
        thread.join(2)
        os.close(read_fd)
    assert server.should_exit and not thread.is_alive()


def test_cancel_while_allocating_coalesces_disconnect_and_preserves_other_instance():
    async def scenario():
        p = SlowAllocation()
        rm = runtime(p)
        async with rm.hub.subscribe() as listener:
            con = asyncio.create_task(rm.connect("L4"))
            await asyncio.wait_for(p.ready.wait(), 1)
            duplicate = asyncio.create_task(rm.connect("L4"))
            with pytest.raises(ProviderError, match="更换"):
                await rm.connect("T4")
            assert p.started == 1
            for _ in range(12):
                s = await asyncio.wait_for(rm.status(), .25)
                assert (s["state"], s["cuRemaining"]) == ("connecting", 19.75)
            assert p.cu_reads == 0
            d1 = asyncio.create_task(rm.disconnect())
            await asyncio.wait_for(p.release_started.wait(), 1)
            d2 = asyncio.create_task(rm.disconnect())
            assert not con.done()  # never announce release before provider confirms it
            assert p.owned == {"ours", "someone-elses-notebook"}
            with pytest.raises(ProviderError, match="释放"):
                await rm.connect("T4")
            p.released.set()
            outcomes = await asyncio.wait_for(asyncio.gather(con, duplicate, d1, d2), 1)
            assert {s["state"] for s in outcomes} == {"disconnected"}
            assert {s["cuRemaining"] for s in outcomes} == {19.75}
            assert p.stops == 1 and p.owned == {"someone-elses-notebook"}
            events = [listener.get_nowait() for _ in range(listener.qsize())]
            states = [(e["payload"]["state"], e["payload"]["gpuTier"], e["payload"]["cuRemaining"])
                      for e in events if e["type"] == "telemetry.tick"]
            assert states == [("connecting", "L4", 0), ("connecting", "L4", 19.75),
                              ("disconnected", "L4", 19.75)]
        await rm.stop()
    asyncio.run(scenario())


def test_unconfirmed_release_keeps_error_and_can_retry():
    async def scenario():
        p = SlowAllocation()
        rm = runtime(p)
        con = asyncio.create_task(rm.connect("T4"))
        await p.ready.wait()
        p.fail_release = True
        p.released.set()
        with pytest.raises(ProviderError):
            await rm.disconnect()
        with pytest.raises(ProviderError):
            await con
        assert (await rm.status())["state"] == "error" and "ours" in p.owned
        with pytest.raises(ProviderError, match="断开"):
            await rm.connect("L4")
        p.fail_release = False
        assert (await rm.disconnect())["state"] == "disconnected"
        assert p.owned == {"someone-elses-notebook"}
        await rm.stop()
    asyncio.run(scenario())


def test_cancelled_disconnect_http_waiter_does_not_abandon_release():
    async def scenario():
        p = SlowAllocation()
        rm = runtime(p)
        con = asyncio.create_task(rm.connect("L4"))
        await p.ready.wait()
        d = asyncio.create_task(rm.disconnect())
        await p.release_started.wait()
        d.cancel()
        with pytest.raises(asyncio.CancelledError):
            await d
        p.released.set()
        assert (await asyncio.wait_for(con, 1))["state"] == "disconnected"
        assert "ours" not in p.owned and p.stops == 1
        await rm.stop()
    asyncio.run(scenario())


def test_disconnect_and_error_status_do_not_wait_for_account_io():
    async def scenario():
        class Provider(SlowAllocation):
            def __init__(self):
                super().__init__()
                self.cu_started = asyncio.Event()
                self.answer = asyncio.Event()

            async def account_cu(self):
                self.cu_reads += 1
                self.cu_started.set()
                await self.answer.wait()
                return 42.75, 0

        p = Provider()
        rm = runtime(p)
        for _ in range(10):
            s = await asyncio.wait_for(rm.status(), .2)
            assert s["state"] == "disconnected" and s["cuRemaining"] == 0
        await asyncio.wait_for(p.cu_started.wait(), .25)
        assert p.cu_reads == 1
        p.answer.set()
        async with rm.hub.subscribe() as q:
            evt = await asyncio.wait_for(q.get(), 1)
            assert evt["payload"]["cuRemaining"] == 42.75
        p.unblock.set()
        with pytest.raises(ProviderError, match="拒绝"):
            await rm.connect("T4")
        # Make another account refresh eligible. A prolonged Google response
        # must not stall even the first error-state status response, or erase CU.
        rm._account_next = 0
        p.answer.clear()
        p.cu_started.clear()
        for _ in range(4):
            st = await asyncio.wait_for(rm.status(), .2)
            assert st["state"] == "error" and st["cuRemaining"] == 19.75
        await asyncio.wait_for(p.cu_started.wait(), .25)
        assert p.cu_reads == 2
        p.released.set()
        await rm.stop()
    asyncio.run(scenario())


def test_logout_discards_late_account_refresh_even_if_provider_ignores_cancel():
    async def scenario():
        class Provider:
            def __init__(self):
                self.started = asyncio.Event()
                self.calls = 0
                self.clears = 0

            def clear_account_cache(self):
                self.clears += 1

            async def account_cu(self):
                self.calls += 1
                self.started.set()
                if self.calls == 1:
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        return 98765.0, 0
                return 0.5, 0

        p = Provider()
        rm = runtime(p)
        async with rm.hub.subscribe() as q:
            assert (await rm.status())["cuRemaining"] == 0
            await p.started.wait()
            await rm.reset_account_cache(refresh=False)
            assert (await rm.status())["cuRemaining"] == 0
            assert p.calls == 1 and p.clears == 1
            await rm.reset_account_cache(refresh=True)
            async with asyncio.timeout(1):
                while True:
                    evt = await q.get()
                    balance = evt["payload"]["cuRemaining"]
                    assert balance != 98765.0
                    if balance == .5:
                        break
            assert p.calls == 2 and p.clears == 2
        await rm.stop()
    asyncio.run(scenario())


def test_cancelled_connect_handler_releases_owned_allocation():
    async def scenario():
        p = SlowAllocation()
        rm = runtime(p)
        handler = asyncio.create_task(rm.connect("T4"))
        await p.ready.wait()
        handler.cancel()
        await asyncio.wait_for(p.release_started.wait(), 1)
        p.released.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(handler, 1)
        assert p.owned == {"someone-elses-notebook"}
        assert (await rm.status())["state"] == "disconnected"
        await rm.stop()
    asyncio.run(scenario())


def test_ws_reports_connected_and_error_without_manual_polling():
    async def scenario():
        class Provider:
            async def connect(self, gpu, high_mem):
                if gpu == "L4":
                    raise ProviderError("显卡不可用。")
                return {"gpuName": "T4", "cuRemaining": 20}

            async def disconnect(self):
                pass

        rm = runtime(Provider())
        async with rm.hub.subscribe() as q:
            await rm.connect("T4")
            await rm.disconnect()
            with pytest.raises(ProviderError):
                await rm.connect("L4")
            await rm.disconnect()
            events = [q.get_nowait() for _ in range(q.qsize())]
            ticks = [e["payload"] for e in events if e["type"] == "telemetry.tick"]
            assert [t["state"] for t in ticks] == ["connecting", "connected", "disconnected",
                                                     "connecting", "error", "disconnected"]
            assert [t["gpuTier"] for t in ticks] == ["T4"] * 3 + ["L4"] * 3
            assert all("gpuName" not in t and "tunnelPort" not in t for t in ticks)
            assert [t["cuRemaining"] for t in ticks] == [0] + [20] * 5
        await rm.stop()
    asyncio.run(scenario())
