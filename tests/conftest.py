"""Global pytest configuration — loads HA custom component test fixtures."""

import socket as _socket
import sys as _sys

import pytest

pytest_plugins = "pytest_homeassistant_custom_component"

if _sys.platform == "win32" and not hasattr(_socket, "AF_UNIX"):
    # This Python build lacks AF_UNIX, so asyncio's event-loop self-pipe
    # falls back to socket._fallback_socketpair: two AF_INET loopback
    # sockets. pytest-socket (loaded via phcc) blocks non-unix socket
    # creation, which breaks ProactorEventLoop setup on Windows. Restore
    # the real socket class just for pair creation; the guard stays in
    # place for everything else. Linux/macOS CI is unaffected.
    _true_socket_class = _socket.socket
    _real_socketpair = _socket.socketpair

    def _unguarded_socketpair(*args, **kwargs):
        previous = _socket.socket
        _socket.socket = _true_socket_class
        try:
            return _real_socketpair(*args, **kwargs)
        finally:
            _socket.socket = previous

    _socket.socketpair = _unguarded_socketpair


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Tell HA's loader to also search custom_components/ in this repo."""
    return
