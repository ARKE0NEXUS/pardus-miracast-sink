"""GTK-side client for the Wi-Fi Direct helper.

Connects to the helper's Unix socket. Does not start RTSP; the window does
that with open_rtsp() once the helper reports a peer address.
"""

import json
import socket
import threading
from typing import Callable, Optional

from p2p.control_socket import pop_lines, socket_path, write_message
from p2p.nm_coexistence import WifiInterfaceInfo, detect_wifi_interfaces


class P2pController:
    def __init__(
        self,
        on_event: Optional[Callable[[dict], None]] = None,
        on_exit: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._on_event = on_event
        self._on_exit = on_exit
        self._sock: Optional[socket.socket] = None
        self._reader: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    @staticmethod
    def list_interfaces() -> list[WifiInterfaceInfo]:
        return detect_wifi_interfaces()

    @property
    def is_running(self) -> bool:
        return self._sock is not None

    def start(
        self,
        iface: str,
        device_name: str,
        go_intent: int = 14,
        wps_mode: str = "pbc",
        pin: str = "",
        auto_accept: bool = True,
        autonomous_go: bool = False,
    ) -> None:
        if not self.is_running and not self._connect():
            return
        self.send_command(
            {
                "cmd": "start",
                "iface": iface,
                "device_name": device_name,
                "go_intent": go_intent,
                "wps_mode": wps_mode,
                "pin": pin,
                "auto_accept": auto_accept,
                "autonomous_go": autonomous_go,
            }
        )

    def send_command(self, payload: dict) -> bool:
        with self._lock:
            sock = self._sock
            if sock is None:
                return False
            try:
                write_message(sock, payload)
                return True
            except OSError:
                return False

    def accept_peer(self, peer_path: str, wps_method: str = "pbc", pin: str = "") -> None:
        self.send_command(
            {"cmd": "accept_peer", "peer_path": peer_path, "wps_method": wps_method, "pin": pin}
        )

    def reject_peer(self, peer_path: str) -> None:
        self.send_command({"cmd": "reject_peer", "peer_path": peer_path})

    def set_session_busy(self, busy: bool) -> None:
        self.send_command({"cmd": "set_session_busy", "busy": busy})

    def stop(self) -> None:
        if self._sock is None:
            return
        self.send_command({"cmd": "stop"})
        self._close()

    def _connect(self) -> bool:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(3)
        try:
            sock.connect(socket_path())
        except PermissionError as exc:
            sock.close()
            self._fail("forbidden", str(exc))
            return False
        except OSError as exc:
            sock.close()
            self._fail("service_down", str(exc))
            return False
        sock.settimeout(None)
        self._sock = sock
        self._reader = threading.Thread(target=self._read_loop, name="wfd-control", daemon=True)
        self._reader.start()
        return True

    def _fail(self, code: str, message: str) -> None:
        if self._on_event:
            self._on_event({"event": "error", "code": code, "message": message})

    def _read_loop(self) -> None:
        sock = self._sock
        buf = bytearray()
        try:
            while sock is not None:
                try:
                    chunk = sock.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                for line in pop_lines(buf):
                    line = line.strip()
                    if not line or self._on_event is None:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        event = {"event": "log", "message": line}
                    self._on_event(event)
        finally:
            self._close()
            if self._on_exit:
                self._on_exit(0)

    def _close(self) -> None:
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        reader = self._reader
        if reader is not None and reader is not threading.current_thread():
            self._reader = None
            reader.join(timeout=2)
            return
        self._reader = None
