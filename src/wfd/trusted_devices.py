"""Manage trusted Miracast sender devices (classroom/ETAP allowlist)."""

import json
import os
from pathlib import Path
from typing import Dict, Optional


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "pardus" / "pardus-miracast-sink"


class TrustedDeviceStore:
    """Persists teacher/trusted sender MAC addresses for zero-prompt reconnect."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or (default_config_dir() / "trusted_devices.json")
        self._devices: Dict[str, str] = {}
        self.load()

    @staticmethod
    def normalize_mac(mac: str) -> str:
        return mac.strip().lower()

    def load(self) -> None:
        if not self.path.is_file():
            self._devices = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._devices = {
                    self.normalize_mac(k): str(v)
                    for k, v in data.items()
                    if isinstance(k, str) and k.strip()
                }
        except (OSError, json.JSONDecodeError):
            self._devices = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._devices, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def is_trusted(self, mac: str) -> bool:
        norm = self.normalize_mac(mac)
        return bool(norm) and norm in self._devices

    def add(self, mac: str, name: str) -> None:
        norm = self.normalize_mac(mac)
        if not norm:
            return
        self._devices[norm] = name.strip() or norm
        self.save()

    def remove(self, mac: str) -> None:
        norm = self.normalize_mac(mac)
        if norm in self._devices:
            del self._devices[norm]
            self.save()

    def list_all(self) -> Dict[str, str]:
        return dict(self._devices)
