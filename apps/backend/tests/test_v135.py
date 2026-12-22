import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock
import pytest
from bettercolab_backend import drive_auth
from bettercolab_backend.gallery_manager import desktop_exports


def test_exports_confined_to_desktop_data(monkeypatch, tmp_path):
    home = tmp_path / "profile"
    state = home / ".bettercolab"
    state.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    option = state / "desktop-cache.txt"
    for denied in (tmp_path, home, home / "unknown", Path("relative")):
        option.write_text(str(denied), encoding="utf8")
        assert desktop_exports(state) is None
    directory = home / "app-data"
    directory.mkdir()
    option.write_text(str(directory), encoding="utf-8-sig")
    assert desktop_exports(state) == directory.resolve() / "Exports"


@pytest.mark.parametrize("success", [True, False])
def test_drive_launch_confirmed_before_fallback(monkeypatch, success):
    async def run():
        monkeypatch.setattr(drive_auth.AuthManager, "validate_drive_uri", lambda value: None)
        monkeypatch.setenv("BETTERCOLAB_DESKTOP_DRIVE", "1")
        c = drive_auth.DriveConfirmation()
        progress = AsyncMock()
        opener = AsyncMock(side_effect=None if success else OSError())
        task = asyncio.create_task(c.wait("fixture", opener, progress, time.monotonic()+60))
        await asyncio.sleep(0)
        key = c.pending_id
        answer = await asyncio.wait_for(c.browser(key, False), 2)
        assert answer["requested"] is success
        opener.assert_awaited_once_with("fixture")
        assert c.confirm(key)
        await task
        assert c.destination(answer["ticket"]) is None
    asyncio.run(run())
