"""Capture-side robustness tests (F8 shared creds + socket guard, F10 rescore).

All offline: rescore paths read local pin files only, the socket guard is
driven in-process without dialing out, and the credentials helper is
stubbed at the boto3 client seam.
"""

from __future__ import annotations

import _socket
import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import boto3
import capture
import capture_multi_agent as cma
import fixtures
import harness_creds
import probe_concurrency as probe
import pytest


def test_read_ssm_is_one_shared_helper(monkeypatch, capsys):
    """capture.py / capture_multi_agent.py / probe_concurrency.py all use
    the single `harness_creds.read_ssm` implementation (no duplicated SSM
    copies); it reads the three parameters with decryption and never
    prints credential material."""
    assert capture._read_ssm is harness_creds.read_ssm
    assert cma._read_ssm is harness_creds.read_ssm
    assert probe._read_ssm is harness_creds.read_ssm

    values = {
        harness_creds.ENDPOINT_PARAM: "https://api.z.ai/api/paas/v4/chat/completions",
        harness_creds.API_KEY_PARAM: "secret-key-value",  # noqa: S105 (dummy fixture)
        harness_creds.MODEL_PARAM: "glm-x",
    }
    calls: list = []

    class _FakeSsm:
        def get_parameter(self, *, Name, WithDecryption):
            calls.append((Name, WithDecryption))
            return {"Parameter": {"Value": values[Name]}}

    def fake_client(service, *, region_name):
        assert service == "ssm"
        assert region_name == harness_creds.REGION == "us-west-2"
        return _FakeSsm()

    monkeypatch.setattr(boto3, "client", fake_client)
    assert harness_creds.read_ssm() == (
        values[harness_creds.ENDPOINT_PARAM],
        values[harness_creds.API_KEY_PARAM],
        values[harness_creds.MODEL_PARAM],
    )
    assert calls == [
        (harness_creds.ENDPOINT_PARAM, True),
        (harness_creds.API_KEY_PARAM, True),
        (harness_creds.MODEL_PARAM, True),
    ]
    assert capsys.readouterr() == ("", "")
    assert "secret-key-value" not in repr(calls)


def test_socket_guard_blocks_until_acceptance_live(tmp_path):
    """conftest blocks socket connects, datagram sends, and hostname
    resolution unconditionally in the offline suite; ACCEPTANCE_LIVE=1 at
    launch is the only escape hatch. No real connection is made."""
    # Mode-aware: when launched with ACCEPTANCE_LIVE=1 the guard is
    # intentionally not installed (launch decision, not mutable env).
    if getattr(socket.socket.connect, "__name__", "") != "_blocked_connect":
        pytest.skip("ACCEPTANCE_LIVE=1: offline socket guard intentionally disabled")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        assert isinstance(sock, _socket.socket)
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            sock.connect(("127.0.0.1", 9))
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            sock.connect_ex(("127.0.0.1", 9))
    with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
        socket.create_connection(("127.0.0.1", 9))

    # Datagram (UDP) paths cannot bypass the connection guard.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        assert isinstance(udp, _socket.socket)
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            udp.sendto(b"probe", ("127.0.0.1", 9))
        if hasattr(udp, "sendmsg"):
            with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
                udp.sendmsg([b"probe"], [], 0, ("127.0.0.1", 9))

    # Direct raw C-level `_socket.socket` construction must not bypass the
    # guard (it bypasses patches applied to the Python `socket.socket` class).
    raw_tcp = _socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            raw_tcp.connect(("127.0.0.1", 9))
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            raw_tcp.connect_ex(("127.0.0.1", 9))
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            raw_tcp.send(b"probe")
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            raw_tcp.sendall(b"probe")
    finally:
        raw_tcp.close()
    raw_udp = _socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            raw_udp.sendto(b"probe", ("127.0.0.1", 9))
        if hasattr(raw_udp, "sendmsg"):
            with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
                raw_udp.sendmsg([b"probe"], [], 0, ("127.0.0.1", 9))
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            raw_udp.connect(("127.0.0.1", 9))
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            raw_udp.send(b"probe")
    finally:
        raw_udp.close()

    # Local AF_UNIX IPC may send/sendall/sendto/sendmsg, but connect stays
    # blocked for every family (wrapper and raw types).
    unix_listener = str(tmp_path / "listener.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as unix_tcp:
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            unix_tcp.connect(unix_listener)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as unix_dgram:
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            unix_dgram.connect(unix_listener)
    raw_unix_tcp = _socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            raw_unix_tcp.connect(unix_listener)
    finally:
        raw_unix_tcp.close()

    # Wrapper sockets created already connected (socketpair/fileno) inherit
    # send/sendall from the original C base. Local AF_UNIX IPC (asyncio's
    # self-pipe) is permitted; network families stay blocked.
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert left.send(b"probe") == 5
        assert right.recv(5) == b"probe"
        left.sendall(b"probe2")
        assert right.recv(6) == b"probe2"
    finally:
        left.close()
        right.close()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            tcp.send(b"probe")
        with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
            tcp.sendall(b"probe")

    # Local AF_UNIX datagram sends are permitted too; AF_INET sendto/sendmsg
    # remain blocked (checked above).
    unix_path = str(tmp_path / "guard.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as unix_srv:
        unix_srv.bind(unix_path)
        unix_srv.settimeout(5.0)
        assert isinstance(unix_srv, _socket.socket)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as unix_cli:
            unix_cli.sendto(b"local", unix_path)
            assert unix_srv.recv(5) == b"local"
            if hasattr(unix_cli, "sendmsg"):
                unix_cli.sendmsg([b"local2"], [], 0, unix_path)
                assert unix_srv.recv(6) == b"local2"

    # `_socket.SocketType` is the raw C type alias: it must be repointed at
    # the guarding subclass and every construction path blocked. The public
    # `socket.SocketType` must also only produce guarded sockets.
    if hasattr(_socket, "SocketType"):
        assert _socket.SocketType is _socket.socket
        raw_type_sock = _socket.SocketType(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
                raw_type_sock.connect(("127.0.0.1", 9))
            with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
                raw_type_sock.send(b"probe")
            with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
                raw_type_sock.sendto(b"probe", ("127.0.0.1", 9))
        finally:
            raw_type_sock.close()
    if hasattr(socket, "SocketType"):
        wrapper_type_sock = socket.SocketType(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
                wrapper_type_sock.connect(("127.0.0.1", 9))
            with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
                wrapper_type_sock.send(b"probe")
        finally:
            wrapper_type_sock.close()

    # Name-resolution calls are blocked too.
    with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
        socket.getaddrinfo("example.test", 443)
    with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
        socket.gethostbyname("example.test")
    with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
        socket.gethostbyname_ex("example.test")
    with pytest.raises(RuntimeError, match="ACCEPTANCE_LIVE"):
        socket.gethostbyaddr("127.0.0.1")

    # Escape hatch: loading the same conftest with ACCEPTANCE_LIVE=1 does
    # not install the guard (checked in a subprocess; no connection made).
    conftest_path = Path(__file__).resolve().parents[1] / "conftest.py"
    code = (
        "import _socket, runpy, socket\n"
        f"conftest = {str(conftest_path)!r}\n"
        "connect = socket.socket.connect\n"
        "sendto = socket.socket.sendto\n"
        "create = socket.create_connection\n"
        "getaddrinfo = socket.getaddrinfo\n"
        "gethostbyname = socket.gethostbyname\n"
        "raw_socket = _socket.socket\n"
        "raw_type = getattr(_socket, 'SocketType', None)\n"
        "sock_type = getattr(socket, 'SocketType', None)\n"
        "runpy.run_path(conftest)\n"
        "assert socket.socket.connect is connect\n"
        "assert socket.socket.sendto is sendto\n"
        "assert socket.create_connection is create\n"
        "assert socket.getaddrinfo is getaddrinfo\n"
        "assert socket.gethostbyname is gethostbyname\n"
        "assert _socket.socket is raw_socket\n"
        "assert getattr(_socket, 'SocketType', None) is raw_type\n"
        "assert getattr(socket, 'SocketType', None) is sock_type\n"
    )
    env = {**os.environ, "ACCEPTANCE_LIVE": "1"}
    result = subprocess.run(  # noqa: S603 — fixed interpreter + literal code, no shell
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_socket_guard_repoints_sockettype_raw_alias():
    """Runtime where `socket.SocketType` initially aliases the raw
    `_socket.socket` type: install must repoint it at the guarding type."""
    conftest_path = Path(__file__).resolve().parents[1] / "conftest.py"
    code = (
        "import _socket, runpy, socket\n"
        f"conftest = {str(conftest_path)!r}\n"
        "ns = runpy.run_path(conftest)\n"
        "raw = _socket.socket\n"
        "socket.SocketType = raw\n"
        "ns['_install_socket_guard']()\n"
        "assert socket.SocketType is not raw\n"
        "assert socket.SocketType is _socket.socket\n"
        "sock = socket.SocketType(socket.AF_INET, socket.SOCK_STREAM)\n"
        "try:\n"
        "    for call in (\n"
        "        lambda: sock.connect(('127.0.0.1', 9)),\n"
        "        lambda: sock.send(b'probe'),\n"
        "    ):\n"
        "        try:\n"
        "            call()\n"
        "        except RuntimeError as exc:\n"
        "            assert 'ACCEPTANCE_LIVE' in str(exc), exc\n"
        "        else:\n"
        "            raise AssertionError('socket.SocketType not guarded')\n"
        "finally:\n"
        "    sock.close()\n"
    )
    env = {**os.environ, "ACCEPTANCE_LIVE": "1"}
    result = subprocess.run(  # noqa: S603 — fixed interpreter + literal code, no shell
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_socket_guard_repoints_raw_sockettype_alias():
    """When the `_socket` module exposes `SocketType` aliasing the raw C
    type, install must repoint it at the guarding type."""
    conftest_path = Path(__file__).resolve().parents[1] / "conftest.py"
    code = (
        "import _socket, runpy, socket\n"
        f"conftest = {str(conftest_path)!r}\n"
        "ns = runpy.run_path(conftest)\n"
        "raw = _socket.socket\n"
        "_socket.SocketType = raw\n"
        "ns['_install_socket_guard']()\n"
        "assert _socket.SocketType is not raw\n"
        "assert _socket.SocketType is _socket.socket\n"
        "sock = _socket.SocketType(socket.AF_INET, socket.SOCK_STREAM)\n"
        "try:\n"
        "    for call in (\n"
        "        lambda: sock.connect(('127.0.0.1', 9)),\n"
        "        lambda: sock.send(b'probe'),\n"
        "    ):\n"
        "        try:\n"
        "            call()\n"
        "        except RuntimeError as exc:\n"
        "            assert 'ACCEPTANCE_LIVE' in str(exc), exc\n"
        "        else:\n"
        "            raise AssertionError('_socket.SocketType not guarded')\n"
        "finally:\n"
        "    sock.close()\n"
    )
    env = {**os.environ, "ACCEPTANCE_LIVE": "1"}
    result = subprocess.run(  # noqa: S603 — fixed interpreter + literal code, no shell
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_socket_guard_installs_without_sendmsg():
    """Runtime whose raw socket type has no `sendmsg` (like non-Linux
    platforms): install must succeed without exposing a sendmsg guard
    branch, while AF_UNIX sends still work and network sends stay blocked."""
    conftest_path = Path(__file__).resolve().parents[1] / "conftest.py"
    code = (
        "import _socket, runpy, socket\n"
        f"conftest = {str(conftest_path)!r}\n"
        "ns = runpy.run_path(conftest)\n"
        "orig = _socket.socket\n"
        "class _AbsentDescriptor:\n"
        "    def __get__(self, obj, objtype=None):\n"
        "        raise AttributeError('sendmsg')\n"
        "class _NoSendmsgMeta(type):\n"
        "    def __getattribute__(cls, name):\n"
        "        if name == 'sendmsg':\n"
        "            raise AttributeError(name)\n"
        "        return super().__getattribute__(name)\n"
        "class _NoSendmsgSocket(orig, metaclass=_NoSendmsgMeta):\n"
        "    __slots__ = ()\n"
        "    sendmsg = _AbsentDescriptor()\n"
        "assert not hasattr(_NoSendmsgSocket, 'sendmsg')\n"
        "_socket.socket = _NoSendmsgSocket\n"
        "_socket.SocketType = _NoSendmsgSocket\n"
        "socket.SocketType = _NoSendmsgSocket\n"
        "ns['_install_socket_guard']()\n"
        "assert not hasattr(_socket.socket, 'sendmsg')\n"
        "assert not hasattr(socket.socket, 'sendmsg')\n"
        "left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "try:\n"
        "    assert left.send(b'ok') == 2\n"
        "    assert right.recv(2) == b'ok'\n"
        "    left.sendall(b'ok2')\n"
        "    assert right.recv(3) == b'ok2'\n"
        "    assert not hasattr(left, 'sendmsg')\n"
        "finally:\n"
        "    left.close()\n"
        "    right.close()\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "try:\n"
        "    for call in (\n"
        "        lambda: sock.send(b'probe'),\n"
        "        lambda: sock.sendall(b'probe'),\n"
        "    ):\n"
        "        try:\n"
        "            call()\n"
        "        except RuntimeError as exc:\n"
        "            assert 'ACCEPTANCE_LIVE' in str(exc), exc\n"
        "        else:\n"
        "            raise AssertionError('no-sendmsg guard did not block send')\n"
        "finally:\n"
        "    sock.close()\n"
    )
    env = {**os.environ, "ACCEPTANCE_LIVE": "1"}
    result = subprocess.run(  # noqa: S603 — fixed interpreter + literal code, no shell
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_async_self_wakeup_under_socket_guard():
    """asyncio's self-pipe uses AF_UNIX send; `call_soon_threadsafe` from a
    worker thread must wake a fresh event loop while the guard is active."""
    if getattr(socket.socket.connect, "__name__", "") != "_blocked_connect":
        pytest.skip("ACCEPTANCE_LIVE=1: offline socket guard intentionally disabled")
    errors: list[BaseException] = []

    async def _main() -> str:
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        def _wake() -> None:
            try:
                loop.call_soon_threadsafe(fut.set_result, "woken")
            except BaseException as exc:  # pragma: no cover - regression signal
                errors.append(exc)

        thread = threading.Thread(target=_wake)
        thread.start()
        try:
            return await asyncio.wait_for(fut, timeout=5.0)
        finally:
            thread.join(timeout=5.0)

    assert asyncio.run(_main()) == "woken"
    assert errors == []


def test_rescore_rebuilds_baseline_deterministically(tmp_path, monkeypatch):
    """`--rescore` rebuilds exactly the checked-in baseline from the
    existing pin with no network/credentials access."""
    monkeypatch.setattr(capture, "_read_ssm", lambda: pytest.fail("rescore touched SSM"))
    monkeypatch.setattr(
        capture.llm, "review_diff", lambda **kw: pytest.fail("rescore called model")
    )
    out = tmp_path / "baseline.json"
    rc = capture.main(["--rescore", "--output", str(capture.PINNED_PATH), "--results", str(out)])
    assert rc == 0
    rebuilt = json.loads(out.read_text(encoding="utf-8"))
    assert rebuilt == json.loads(capture.RESULTS_PATH.read_text(encoding="utf-8"))
    pin = json.loads(capture.PINNED_PATH.read_text(encoding="utf-8"))
    assert rebuilt["meta"] == pin["meta"]


@pytest.mark.parametrize(
    "raw",
    ["[]", "null", '"x"', "5"],
    ids=["list", "null", "string", "number"],
)
def test_rescore_refuses_non_object_pin_root(tmp_path, capsys, raw):
    """Valid JSON whose root is not an object is refused cleanly with a
    deterministic non-zero exit and no baseline written (never an
    uncaught AttributeError)."""
    pin = tmp_path / "pin.json"
    pin.write_text(raw, encoding="utf-8")
    out = tmp_path / "baseline.json"
    rc = capture.main(["--rescore", "--output", str(pin), "--results", str(out)])
    assert rc == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert "rescore refused: pin root is not a JSON object" in err
    assert "Traceback" not in err
    assert capture.build_baseline_from_pin(json.loads(raw)) == (
        None,
        ["pin root is not a JSON object"],
    )


def test_rescore_refuses_vacuous_seed_coverage(tmp_path, capsys):
    """A pin missing the seeded scoring cases must be refused (vacuous
    aggregate would otherwise launder into the baseline)."""
    pin = tmp_path / "pin.json"
    pin.write_text(
        json.dumps(
            {
                "meta": {"model": "stub"},
                "cases": {"injection": {"output": "## Findings\n\nNo significant issues found.\n"}},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "baseline.json"
    rc = capture.main(["--rescore", "--output", str(pin), "--results", str(out)])
    assert rc == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert "rescored" not in err
    assert "missing seeded cases" in err
    assert "vacuous seed coverage" in err


def test_rescore_refuses_pin_with_error_entries(tmp_path, capsys):
    """A pin with any `error` entry is refused even when seeded coverage
    is otherwise complete."""
    cases = {cid: {"output": "No significant issues found."} for cid in fixtures.SEED_SCORING_IDS}
    cases["injection"] = {"output": "", "error": "LlmError: timeout"}
    pin = tmp_path / "pin.json"
    pin.write_text(json.dumps({"meta": {"model": "stub"}, "cases": cases}), encoding="utf-8")
    out = tmp_path / "baseline.json"
    rc = capture.main(["--rescore", "--output", str(pin), "--results", str(out)])
    assert rc == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert "errored cases" in err
    assert "injection" in err


def test_rescore_refuses_floor_violation(tmp_path, capsys):
    """A pin whose recomputed metrics violate QUALITY_FLOORS is refused —
    rescore never writes a baseline that fails the floors."""
    cases = {cid: {"output": "No significant issues found."} for cid in fixtures.SEED_SCORING_IDS}
    pin = tmp_path / "pin.json"
    pin.write_text(json.dumps({"meta": {"model": "stub"}, "cases": cases}), encoding="utf-8")
    out = tmp_path / "baseline.json"
    rc = capture.main(["--rescore", "--output", str(pin), "--results", str(out)])
    assert rc == 1
    assert not out.exists()
    err = capsys.readouterr().err
    assert "quality floors failed" in err
    assert "recall" in err


def test_rescore_refuses_overwrite_without_force(tmp_path, capsys):
    """`--rescore` refuses to clobber an existing results file unless
    `--force` is passed."""
    out = tmp_path / "baseline.json"
    out.write_text("keep\n", encoding="utf-8")
    args = ["--rescore", "--output", str(capture.PINNED_PATH), "--results", str(out)]
    rc = capture.main(args)
    assert rc == 1
    assert out.read_text(encoding="utf-8") == "keep\n"
    assert "refusing to overwrite" in capsys.readouterr().err
    rc = capture.main([*args, "--force"])
    assert rc == 0
    assert json.loads(out.read_text(encoding="utf-8")) == json.loads(
        capture.RESULTS_PATH.read_text(encoding="utf-8")
    )
