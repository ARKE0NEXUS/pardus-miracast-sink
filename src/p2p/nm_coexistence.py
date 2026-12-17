"""Helpers for discovering Wi-Fi P2P capabilities and coexisting with NetworkManager."""

from dataclasses import dataclass
import re
import subprocess
from typing import Dict, List, Optional


NM_BUS_NAME = "org.freedesktop.NetworkManager"
NM_ROOT_PATH = "/org/freedesktop/NetworkManager"
NM_DEVICE_IFACE = "org.freedesktop.NetworkManager.Device"
DBUS_PROPS_IFACE = "org.freedesktop.DBus.Properties"
NM_DEVICE_TYPE_WIFI_P2P = 30


@dataclass(frozen=True)
class WifiInterfaceInfo:
    """Detected wireless adapter and its Wi-Fi Direct / concurrency capabilities."""

    ifname: str
    phy: str
    p2p_supported: bool
    mcc_supported: bool
    active_freq_mhz: Optional[int] = None
    p2p_dev_ifname: Optional[str] = None


def is_p2p_managed_name(ifname: str) -> bool:
    """Return True only for virtual P2P interfaces (never primary Wi-Fi STA)."""
    return ifname.startswith("p2p-dev-") or ifname.startswith("p2p-")


def parse_iw_dev_output(text: str) -> Dict[str, dict]:
    """
    Parse `iw dev` output into a map keyed by interface name or virtual wdev id.
    """
    entries: Dict[str, dict] = {}
    current_phy: Optional[str] = None
    current: Optional[dict] = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if raw_line.startswith("phy#"):
            current_phy = raw_line.strip().replace("#", "")
            current = None
            continue
        if line.startswith("Interface "):
            ifname = line.split(None, 1)[1].strip()
            current = {
                "ifname": ifname,
                "phy": current_phy or "phy0",
                "type": "",
                "freq": None,
            }
            entries[ifname] = current
        elif line.startswith("Unnamed/non-netdev interface"):
            key = f"nonnet-{len(entries)}"
            current = {
                "ifname": None,
                "phy": current_phy or "phy0",
                "type": "",
                "freq": None,
            }
            entries[key] = current
        elif current is not None:
            if line.startswith("type "):
                current["type"] = line.split(None, 1)[1].strip()
            elif line.startswith("channel "):
                match = re.search(r"\((\d+)\s+MHz\)", line)
                if match:
                    current["freq"] = int(match.group(1))
    return entries


def parse_iw_phy_capabilities(text: str) -> tuple[bool, bool]:
    """
    Parse `iw phy <phy> info` output to determine `(p2p_supported, mcc_supported)`.
    """
    has_p2p_go = "P2P-GO" in text
    has_p2p_client = "P2P-client" in text
    p2p_supported = has_p2p_go and has_p2p_client

    mcc_supported = False
    in_combos = False
    combo_lines: List[str] = []

    def _check_combo(buf: List[str]) -> bool:
        joined = " ".join(buf)
        if "managed" not in joined:
            return False
        if "P2P-GO" not in joined and "P2P-client" not in joined:
            return False
        match = re.search(r"#channels\s*<=\s*(\d+)", joined)
        return bool(match and int(match.group(1)) >= 2)

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("valid interface combinations:"):
            in_combos = True
            combo_lines = []
            continue
        if in_combos:
            if not raw_line.startswith("\t"):
                if combo_lines and _check_combo(combo_lines):
                    mcc_supported = True
                in_combos = False
                combo_lines = []
                continue
            if line.startswith("*"):
                if combo_lines and _check_combo(combo_lines):
                    mcc_supported = True
                combo_lines = [line]
            else:
                combo_lines.append(line)

    if in_combos and combo_lines and _check_combo(combo_lines):
        mcc_supported = True

    return p2p_supported, mcc_supported


def parse_nmcli_device_status(text: str) -> List[tuple[str, str, str]]:
    """Parse `nmcli -t -f DEVICE,TYPE,STATE device status` lines."""
    devices: List[tuple[str, str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(":", 2)
        if len(parts) == 3:
            devices.append((parts[0], parts[1], parts[2]))
    return devices


def detect_wifi_interfaces() -> List[WifiInterfaceInfo]:
    """Discover local Wi-Fi interfaces and their P2P/concurrency capabilities."""
    import os

    c_env = {**os.environ, "LC_ALL": "C"}
    try:
        iw_dev = subprocess.run(
            ["iw", "dev"], capture_output=True, text=True, env=c_env, timeout=3, check=False
        )
    except OSError:
        iw_dev = None

    if iw_dev is None or iw_dev.returncode != 0:
        return []

    parsed = parse_iw_dev_output(iw_dev.stdout)
    nm_p2p_devs: Dict[str, str] = {}
    try:
        nm_res = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device", "status"],
            capture_output=True,
            text=True,
            env=c_env,
            timeout=3,
            check=False,
        )
        if nm_res.returncode == 0:
            for dev, dtype, _state in parse_nmcli_device_status(nm_res.stdout):
                if dtype == "wifi-p2p" and dev.startswith("p2p-dev-"):
                    base = dev[len("p2p-dev-") :]
                    nm_p2p_devs[base] = dev
    except OSError:
        pass

    phy_caps: Dict[str, tuple[bool, bool]] = {}
    results: List[WifiInterfaceInfo] = []

    for info in parsed.values():
        ifname = info.get("ifname")
        if not ifname or is_p2p_managed_name(ifname):
            continue
        if info.get("type") not in ("managed", "AP", ""):
            continue
        phy = info["phy"]
        if phy not in phy_caps:
            try:
                phy_out = subprocess.run(
                    ["iw", "phy", phy, "info"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                phy_caps[phy] = (
                    parse_iw_phy_capabilities(phy_out.stdout)
                    if phy_out.returncode == 0
                    else (False, False)
                )
            except OSError:
                phy_caps[phy] = (False, False)

        p2p_ok, mcc_ok = phy_caps[phy]
        results.append(
            WifiInterfaceInfo(
                ifname=ifname,
                phy=phy,
                p2p_supported=p2p_ok,
                mcc_supported=mcc_ok,
                active_freq_mhz=info.get("freq"),
                p2p_dev_ifname=nm_p2p_devs.get(ifname),
            )
        )

    return results


class NmCoexistenceGuard:
    """
    Temporarily marks only P2P virtual devices (`p2p-dev-*` and `p2p-*` group
    interfaces) as unmanaged in NetworkManager while the WFD Sink is active,
    keeping primary Wi-Fi (`wlan0` / `wlp*`) connected and managed.
    """

    def __init__(self, bus=None) -> None:
        self._bus = bus
        self._saved_states: Dict[str, bool] = {}

    def _ensure_bus(self):
        if self._bus is None:
            import dbus

            self._bus = dbus.SystemBus()
        return self._bus

    def _find_device_path(self, ifname: str) -> Optional[str]:
        import dbus

        bus = self._ensure_bus()
        nm_obj = bus.get_object(NM_BUS_NAME, NM_ROOT_PATH)
        nm = dbus.Interface(nm_obj, NM_BUS_NAME)

        try:
            return str(nm.GetDeviceByIpIface(ifname))
        except dbus.DBusException:
            pass

        for path in nm.GetAllDevices():
            dev_obj = bus.get_object(NM_BUS_NAME, path)
            props = dbus.Interface(dev_obj, DBUS_PROPS_IFACE)
            try:
                dev_iface = str(props.Get(NM_DEVICE_IFACE, "Interface"))
            except dbus.DBusException:
                continue
            if dev_iface == ifname:
                return str(path)
        return None

    def unmanage_p2p_interface(self, ifname: str, remember_restore: bool = True) -> bool:
        """Set Managed=False on a P2P interface ONLY; refuses non-P2P interfaces."""
        if not is_p2p_managed_name(ifname):
            raise ValueError(f"Refusing to unmanage non-P2P interface: {ifname}")

        import dbus

        bus = self._ensure_bus()
        dev_path = self._find_device_path(ifname)
        if not dev_path:
            return False

        dev_obj = bus.get_object(NM_BUS_NAME, dev_path)
        props = dbus.Interface(dev_obj, DBUS_PROPS_IFACE)
        current = bool(props.Get(NM_DEVICE_IFACE, "Managed"))
        if remember_restore and dev_path not in self._saved_states:
            self._saved_states[dev_path] = current
        if current:
            props.Set(NM_DEVICE_IFACE, "Managed", dbus.Boolean(False))
        return True

    def restore(self) -> None:
        """Restore NetworkManager `Managed` flags modified for this session."""
        if self._bus is None or not self._saved_states:
            return
        import dbus

        for dev_path, orig_managed in list(self._saved_states.items()):
            try:
                dev_obj = self._bus.get_object(NM_BUS_NAME, dev_path)
                props = dbus.Interface(dev_obj, DBUS_PROPS_IFACE)
                props.Set(NM_DEVICE_IFACE, "Managed", dbus.Boolean(orig_managed))
            except dbus.DBusException:
                pass
        self._saved_states.clear()
