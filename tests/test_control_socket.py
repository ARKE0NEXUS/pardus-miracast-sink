"""Unix-socket control channel. This does not exercise wpa_supplicant or P2P."""

import json
import os
from pathlib import Path
import select
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from p2p.control_socket import ControlServer, pop_lines
from p2p.p2p_controller import P2pController


def test_pop_lines_keeps_a_partial_tail():
    buf = bytearray(b'{"cmd":"start"}\n{"cmd":')
    assert pop_lines(buf) == ['{"cmd":"start"}']
    assert buf == b'{"cmd":'


def _pump(server: ControlServer, stop: threading.Event) -> None:
    while not stop.is_set():
        watch = []
        if server.server_socket is not None:
            watch.append(server.server_socket)
        client = server.client_socket
        if client is not None:
            watch.append(client)
        if not watch:
            time.sleep(0.02)
            continue
        readable, _, _ = select.select(watch, [], [], 0.1)
        if server.server_socket in readable:
            server.accept_ready()
        client = server.client_socket
        if client is not None and client in readable:
            server.client_ready()


def _uid() -> int:
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        pytest.skip("socket ownership is checked on Linux")
    return int(geteuid())


def _start_server(tmp_path: Path):
    path = str(tmp_path / "control.sock")
    server = ControlServer(path)
    server.open({_uid()})
    stop = threading.Event()
    thread = threading.Thread(target=_pump, args=(server, stop), daemon=True)
    thread.start()
    return server, path, stop, thread


def test_socket_allows_connections_for_peer_credential_check(tmp_path):
    server = ControlServer(str(tmp_path / "control.sock"))
    server.open({_uid()})
    try:
        mode = os.stat(server.path).st_mode & 0o777
        assert mode == 0o666
    finally:
        server.close()


def test_authorized_uids_are_refreshed_when_a_client_connects(tmp_path, monkeypatch):
    _uid()
    owner_uid = 42424
    server = ControlServer(
        str(tmp_path / "control.sock"), uid_provider=lambda: {owner_uid}
    )
    server.open({0})
    monkeypatch.setattr("p2p.control_socket.peer_uid", lambda _conn: owner_uid)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(server.path)
        server.accept_ready()
        assert server.client_socket is not None
    finally:
        client.close()
        server.close()


def test_unknown_peer_uid_is_rejected(tmp_path, monkeypatch):
    server, path, stop, thread = _start_server(tmp_path)
    monkeypatch.setattr("p2p.control_socket.peer_uid", lambda _conn: _uid() + 1000)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2)
    try:
        client.connect(path)
        payload = client.recv(256)
        assert json.loads(payload.decode())["code"] == "forbidden"
        assert server.client_socket is None
    finally:
        client.close()
        stop.set()
        thread.join(timeout=2)
        server.close()


def test_controller_roundtrip_and_second_client_rejected(tmp_path, monkeypatch):
    received = []
    server, path, stop, thread = _start_server(tmp_path)

    def on_line(line: str) -> None:
        received.append(json.loads(line))
        server.send({"event": "listening", "device_name": "Tahta"})

    server._on_line = on_line
    monkeypatch.setenv("PARDUS_MIRACAST_SOCKET", path)

    events = []
    controller = P2pController(on_event=events.append)
    try:
        controller.start(iface="wlan0", device_name="Tahta")
        deadline = time.time() + 2
        while time.time() < deadline and not any(ev.get("event") == "listening" for ev in events):
            time.sleep(0.02)
        assert received and received[0]["cmd"] == "start"
        assert received[0]["device_name"] == "Tahta"
        assert any(ev.get("event") == "listening" for ev in events)

        extra = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        extra.settimeout(2)
        extra.connect(path)
        payload = extra.recv(256)
        extra.close()
        assert json.loads(payload.decode())["code"] == "busy"
    finally:
        controller.stop()
        stop.set()
        thread.join(timeout=2)
        server.close()


def test_glib_attach_receives_a_command(tmp_path):
    _uid()
    gi = pytest.importorskip("gi")
    gi.require_version("GLib", "2.0")
    from gi.repository import GLib

    path = str(tmp_path / "glib.sock")
    server = ControlServer(path)
    server.open({os.geteuid()})
    got = []
    holder: dict = {}
    ready = threading.Event()

    def on_line(line: str) -> None:
        got.append(json.loads(line))
        holder["loop"].quit()

    def serve() -> None:
        # io_add_watch attaches to the default context, so run that context.
        holder["loop"] = GLib.MainLoop()
        server.attach(on_line)
        ready.set()
        holder["loop"].run()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert ready.wait(2)

    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(path)
        client.sendall(b'{"cmd":"stop"}\n')
        thread.join(timeout=2)
        assert got == [{"cmd": "stop"}]
    finally:
        client.close()
        if "loop" in holder:
            holder["loop"].quit()
        server.close()
