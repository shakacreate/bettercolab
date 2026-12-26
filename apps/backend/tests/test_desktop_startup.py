"""Offline startup checks. No service, account or runtime is created on bind failure."""
import asyncio
import errno
from contextlib import nullcontext
from unittest.mock import Mock, call

import pytest
import uvicorn

from bettercolab_backend import main


@pytest.mark.parametrize("code,expected", [
    (errno.EADDRINUSE, "BC_BUSY"),
    (errno.EACCES, "BC_DENIED"),
    (errno.EADDRNOTAVAIL, "BC_BIND_FAILED"),
])
def test_desktop_rejects_failed_bind_before_opening_state(monkeypatch, capsys, code, expected):
    listener = Mock()
    monkeypatch.setattr(main, "_desktop_instance", lambda _: nullcontext())
    listener.bind.side_effect = OSError(code, "diagnostic must stay private")
    monkeypatch.setattr(main.socket, "socket", lambda *_: nullcontext(listener))
    monkeypatch.setattr(main, "create_app", lambda **_: pytest.fail("opened application state"))
    with pytest.raises(SystemExit) as error:
        main.main(["--port", "19857", "--desktop-stdin"])
    assert error.value.code == 1
    listener.bind.assert_called_once_with(("127.0.0.1", 19857))
    assert capsys.readouterr().out == expected + "\n"


@pytest.mark.parametrize("stopping", [False, True])
def test_desktop_ready_only_after_successful_startup(monkeypatch, capsys, stopping):
    listener = object()

    async def startup(server, sockets):
        assert sockets == [listener]
        assert not capsys.readouterr().out
        server.started = True
        server.should_exit = stopping

    monkeypatch.setattr(uvicorn.Server, "startup", startup)
    server = main._DesktopServer(uvicorn.Config("unused", port=19857, log_config=None))
    asyncio.run(server.startup(sockets=[listener]))
    assert capsys.readouterr().out == ("" if stopping else "BC_READY 19857\n")


@pytest.mark.parametrize("code", [errno.EADDRINUSE, errno.EACCES])
def test_fallback_uses_same_loopback_socket_and_actual_port(code):
    listener = Mock()
    listener.bind.side_effect = [OSError(code, "busy"), None]
    listener.getsockname.return_value = ("127.0.0.1", 54321)
    assert main._bind_desktop(listener, 8765, True) == 54321
    assert listener.bind.call_args_list == [call(("127.0.0.1", 8765)), call(("127.0.0.1", 0))]
