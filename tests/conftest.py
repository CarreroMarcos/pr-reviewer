"""Pytest bootstrap: Lambda packages `lambda/` as its import root.

Insert the repo's `lambda/` dir into `sys.path` so tests can
`from common.envelope import ...` exactly as deployed code does.

Also installs an unconditional network guard at conftest load: no test
may open a socket connection, send a datagram, or resolve a hostname
unless the run was launched with `ACCEPTANCE_LIVE=1` (the live-acceptance
escape hatch). The decision is made once here — a test module mutating
`os.environ` later can never disable the guard mid-run. Eval capture
tools stub their transport seams instead of dialing out.
"""

from __future__ import annotations

import _socket
import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lambda"))

LIVE_NETWORK_ENV_VAR = "ACCEPTANCE_LIVE"
_BLOCK_MESSAGE = (
    "network access is blocked in the offline test suite; "
    f"set {LIVE_NETWORK_ENV_VAR}=1 for live acceptance tests"
)


def _blocked_connect(self, address):
    raise RuntimeError(_BLOCK_MESSAGE)


def _blocked_connect_ex(self, address):
    raise RuntimeError(_BLOCK_MESSAGE)


def _blocked_create_connection(address, *args, **kwargs):
    raise RuntimeError(_BLOCK_MESSAGE)


def _blocked_getaddrinfo(*args, **kwargs):
    raise RuntimeError(_BLOCK_MESSAGE)


def _blocked_gethostbyname(*args, **kwargs):
    raise RuntimeError(_BLOCK_MESSAGE)


def _install_socket_guard() -> None:
    """Block egress through both the `socket` wrapper and raw `_socket`.

    `socket.socket` is a Python subclass of the immutable C `_socket.socket`
    type, so patching the subclass alone leaves direct `_socket.socket(...)`
    users unguarded. Replace the `_socket` module's socket type with a
    guarding subclass and make `socket.socket` inherit from it, preserving
    `isinstance(socket_socket_instance, _socket.socket)`. Connected sends
    are blocked on the raw type too so a datagram socket cannot egress after
    a connection. Local AF_UNIX IPC (e.g. asyncio's self-pipe) remains
    permitted for send/sendall/sendto/sendmsg through the real C methods;
    connect remains blocked.
    """
    original_send = _socket.socket.send
    original_sendall = _socket.socket.sendall
    original_sendto = _socket.socket.sendto
    original_sendmsg = getattr(_socket.socket, "sendmsg", None)

    def _is_local_unix(sock) -> bool:
        return getattr(sock, "family", None) == socket.AF_UNIX

    def _guarded_send(self, *args, **kwargs):
        if _is_local_unix(self):
            return original_send(self, *args, **kwargs)
        raise RuntimeError(_BLOCK_MESSAGE)

    def _guarded_sendall(self, *args, **kwargs):
        if _is_local_unix(self):
            return original_sendall(self, *args, **kwargs)
        raise RuntimeError(_BLOCK_MESSAGE)

    def _guarded_sendto(self, *args, **kwargs):
        if _is_local_unix(self):
            return original_sendto(self, *args, **kwargs)
        raise RuntimeError(_BLOCK_MESSAGE)

    def _guarded_sendmsg(self, *args, **kwargs):
        if original_sendmsg is not None and _is_local_unix(self):
            return original_sendmsg(self, *args, **kwargs)
        raise RuntimeError(_BLOCK_MESSAGE)

    class _BlockedSocket(_socket.socket):
        __slots__ = ()
        connect = _blocked_connect
        connect_ex = _blocked_connect_ex
        send = _guarded_send
        sendall = _guarded_sendall
        sendto = _guarded_sendto
        if hasattr(_socket.socket, "sendmsg"):
            sendmsg = _guarded_sendmsg

    # Rebase the Python wrapper onto the guarding subclass so
    # `isinstance(socket.socket(...), _socket.socket)` stays True after the
    # raw type rebinding below. `__slots__ = ()` keeps the wrapper layout
    # compatible with the C base (verified on CPython 3.12).
    socket.socket.__bases__ = (_BlockedSocket,)
    socket.create_connection = _blocked_create_connection
    socket.getaddrinfo = _blocked_getaddrinfo
    socket.gethostbyname = _blocked_gethostbyname
    socket.gethostbyname_ex = _blocked_gethostbyname
    socket.gethostbyaddr = _blocked_gethostbyname

    # Keep the `SocketType` aliases aligned with whatever they pointed at
    # before install: on CPython they alias the raw `_socket.socket` type, so
    # repoint them at the guarding subclass (a guarded path whose pre-guard
    # identity relation is preserved). A runtime aliasing the Python
    # `socket.socket` wrapper needs no rebinding because the wrapper inherits
    # the guard methods after the base change above.
    raw_socket_type = _socket.socket
    _socket.socket = _BlockedSocket
    if hasattr(_socket, "SocketType"):
        _socket.SocketType = _BlockedSocket
    if getattr(socket, "SocketType", None) is raw_socket_type:
        socket.SocketType = _BlockedSocket


if os.environ.get(LIVE_NETWORK_ENV_VAR) != "1":
    _install_socket_guard()
