"""Unprivileged P2P controller managing the Polkit-elevated WFD daemon."""

import json
import os
from pathlib import Path
import subprocess
import threading
from typing import Callable, Optional

from p2p.nm_coexistence import WifiInterfaceInfo, detect_wifi_interfaces


INSTALLED_DAEMON = Path("/usr/libexec/pardus-miracast-sink/wfd_p2p_daemon.py")
DEV_DAEMON = Path(__file__).resolve().parent / "wfd_p2p_daemon.py"


class P2pController:
    """Spawns and exchanges JSON events with `wfd_p2p_daemon.py` via pkexec."""

    def __init__(
        self,
        on_event: Optional[Callable[[dict], None]] = None,
        on_exit: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._on_event = on_event
        self._on_exit = on_exit
        self._proc: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    @staticmethod
    def list_interfaces() -> list[WifiInterfaceInfo]:
        return detect_wifi_interfaces()

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _daemon_command(self) -> list[str]:
        if INSTALLED_DAEMON.is_file():
            daemon_path = str(INSTALLED_DAEMON)
        else:
            daemon_path = str(DEV_DAEMON)

        if os.geteuid() == 0:
            return ["/usr/bin/python3", daemon_path]
        return ["pkexec", daemon_path]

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
        if not self.is_running:
            cmd = self._daemon_command()
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            self._reader_thread = threading.Thread(
                target=self._read_loop, name="wfd-daemon-reader", daemon=True
            )
            self._reader_thread.start()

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
            if not self.is_running or self._proc.stdin is None:
                return False
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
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
        if self.is_running:
            self.send_command({"cmd": "quit"})
            try:
                self._proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
        self._proc = None

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    event = {"event": "log", "message": line}
                if self._on_event:
                    self._on_event(event)
        finally:
            rc = proc.wait() if proc.poll() is None else proc.returncode
            if rc != 0 and proc.stderr is not None:
                err_txt = proc.stderr.read().strip()
                if err_txt and self._on_event:
                    self._on_event({"event": "error", "message": err_txt})
            if self._on_exit:
                self._on_exit(rc if rc is not None else 0)
