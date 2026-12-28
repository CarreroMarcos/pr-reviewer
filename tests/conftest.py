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


def _blocked_sendto(self, *args, **kwargs):
    raise RuntimeError(_BLOCK_MESSAGE)


def _blocked_sendmsg(self, *args, **kwargs):
    raise RuntimeError(_BLOCK_MESSAGE)


def _blocked_getaddrinfo(*args, **kwargs):
    raise RuntimeError(_BLOCK_MESSAGE)


def _blocked_gethostbyname(*args, **kwargs):
    raise RuntimeError(_BLOCK_MESSAGE)


if os.environ.get(LIVE_NETWORK_ENV_VAR) != "1":
    socket.socket.connect = _blocked_connect
    socket.socket.connect_ex = _blocked_connect_ex
    socket.socket.sendto = _blocked_sendto
    if hasattr(socket.socket, "sendmsg"):
        socket.socket.sendmsg = _blocked_sendmsg
    socket.create_connection = _blocked_create_connection
    socket.getaddrinfo = _blocked_getaddrinfo
    socket.gethostbyname = _blocked_gethostbyname
    socket.gethostbyname_ex = _blocked_gethostbyname
    socket.gethostbyaddr = _blocked_gethostbyname
