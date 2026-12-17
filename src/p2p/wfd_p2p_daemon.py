#!/usr/bin/python3
"""
Privileged Wi-Fi Direct (P2P) daemon for Pardus Miracast Sink.

Runs via Polkit `pkexec` and communicates with the unprivileged GTK GUI using
newline-delimited JSON on stdin/stdout. Leaves the user's primary Wi-Fi
interface (`wlan0` / `wlp*`) fully managed by NetworkManager while isolating
only `p2p-dev-*` and transient `p2p-*` group interfaces during active sessions.
"""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Dict, Optional

# Support running both from /usr/libexec/... (installed) and from source tree
INSTALLED_SRC = Path("/usr/share/pardus/pardus-miracast-sink/src")
DEV_SRC = Path(__file__).resolve().parents[1]
if (DEV_SRC / "wfd").is_dir():
    sys.path.insert(0, str(DEV_SRC))
elif INSTALLED_SRC.is_dir():
    sys.path.insert(0, str(INSTALLED_SRC))

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

from p2p.nm_coexistence import (
    DBUS_PROPS_IFACE,
    NM_BUS_NAME,
    NM_DEVICE_IFACE,
    NM_ROOT_PATH,
    NmCoexistenceGuard,
    detect_wifi_interfaces,
    is_p2p_managed_name,
)
from wfd.wfd_ie import DEFAULT_WFD_CONTROL_PORT, WfdDeviceType, decode_wfd_ies, encode_wfd_ies

WPAS_BUS_NAME = "fi.w1.wpa_supplicant1"
WPAS_ROOT_PATH = "/fi/w1/wpa_supplicant1"
WPAS_IFACE = "fi.w1.wpa_supplicant1.Interface"
WPAS_P2P_IFACE = "fi.w1.wpa_supplicant1.Interface.P2PDevice"
WPAS_PEER_IFACE = "fi.w1.wpa_supplicant1.Peer"
WPAS_GROUP_IFACE = "fi.w1.wpa_supplicant1.Group"
WPAS_WPS_IFACE = "fi.w1.wpa_supplicant1.Interface.WPS"

GO_IP_CIDR = "192.168.49.1/24"
GO_IP = "192.168.49.1"
DHCP_START = "192.168.49.10"
DHCP_END = "192.168.49.50"

# Wi-Fi Display Primary Device Type: Category 7 (Display), WFA OUI 00:50:F2:04, Subcat 1
DISPLAY_PRIMARY_DEVICE_TYPE = bytes([0x00, 0x07, 0x00, 0x50, 0xF2, 0x04, 0x00, 0x01])


def emit(event: str, **payload) -> None:
    record = {"event": event, **payload}
    sys.stdout.write(json.dumps(record, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def parse_dnsmasq_leases(lease_text: str, preferred_mac: Optional[str] = None) -> Optional[str]:
    """Extract leased IPv4 address from a dnsmasq lease file."""
    fallback_ip: Optional[str] = None
    norm_pref = preferred_mac.lower() if preferred_mac else None
    for raw_line in lease_text.splitlines():
        parts = raw_line.strip().split()
        if len(parts) < 3:
            continue
        _expiry, mac, ip = parts[0], parts[1].lower(), parts[2]
        if not ip.startswith("192.168.49.") or ip == GO_IP:
            continue
        if norm_pref and mac == norm_pref:
            return ip
        if fallback_ip is None:
            fallback_ip = ip
    return fallback_ip


def parse_ip_neigh(neigh_text: str, preferred_mac: Optional[str] = None) -> Optional[str]:
    """Extract peer IPv4 from `ip -4 neigh show dev <iface>` output."""
    fallback_ip: Optional[str] = None
    norm_pref = preferred_mac.lower() if preferred_mac else None
    for raw_line in neigh_text.splitlines():
        parts = raw_line.strip().split()
        if not parts:
            continue
        ip = parts[0]
        if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip) or ip == GO_IP:
            continue
        mac = ""
        if "lladdr" in parts:
            idx = parts.index("lladdr")
            if idx + 1 < len(parts):
                mac = parts[idx + 1].lower()
        if norm_pref and mac == norm_pref:
            return ip
        if fallback_ip is None:
            fallback_ip = ip
    return fallback_ip


def find_executable(*names: str) -> Optional[str]:
    search_path = os.environ.get("PATH", "") + ":/usr/sbin:/sbin:/usr/bin:/bin"
    for name in names:
        found = shutil.which(name, path=search_path)
        if found:
            return found
    return None


class WfdP2pDaemon:
    """Manages wpa_supplicant P2P, WFDIEs, DHCP/IP, and NM coexistence."""

    def __init__(self, loop: GLib.MainLoop) -> None:
        self.loop = loop
        self.bus = dbus.SystemBus()
        self.nm_guard = NmCoexistenceGuard(bus=self.bus)

        self._active = False
        self._p2p_path: Optional[str] = None
        self._p2p_iface_name: Optional[str] = None
        self._base_iface: Optional[str] = None
        self._device_name = "Pardus Ekran"
        self._go_intent = 14
        self._wps_mode = "pbc"
        self._pin = ""
        self._auto_accept = True
        self._autonomous_go = False

        self._listen_timer_id: Optional[int] = None
        self._lease_timer_id: Optional[int] = None
        self._signal_matches = []
        self._dnsmasq_proc: Optional[subprocess.Popen] = None
        self._dhcp_client_proc: Optional[subprocess.Popen] = None
        self._tmp_dir: Optional[tempfile.TemporaryDirectory] = None
        self._lease_file: Optional[Path] = None

        self._group_iface: Optional[str] = None
        self._group_iface_path: Optional[str] = None
        self._group_role: Optional[str] = None
        self._last_peer_mac: Optional[str] = None
        self._last_peer_name: Optional[str] = None
        self._last_peer_rtsp_port: int = DEFAULT_WFD_CONTROL_PORT
        self._recent_connect_attempts: Dict[str, float] = {}
        self._peer_announced = False

    def log(self, message: str) -> None:
        emit("log", message=message)

    def _set_wfd_ies(self, available: bool, clear: bool = False) -> None:
        wpas_obj = self.bus.get_object(WPAS_BUS_NAME, WPAS_ROOT_PATH)
        props = dbus.Interface(wpas_obj, DBUS_PROPS_IFACE)
        if clear:
            data = dbus.Array([], signature="y")
        else:
            raw = encode_wfd_ies(
                device_type=WfdDeviceType.PRIMARY_SINK,
                available=available,
                control_port=DEFAULT_WFD_CONTROL_PORT,
            )
            data = dbus.Array(list(raw), signature="y")
        props.Set(WPAS_BUS_NAME, "WFDIEs", data)

    def _resolve_p2p_interface(self, base_iface: str) -> tuple[str, str]:
        wpas_obj = self.bus.get_object(WPAS_BUS_NAME, WPAS_ROOT_PATH)
        wpas = dbus.Interface(wpas_obj, WPAS_BUS_NAME)

        candidates = [f"p2p-dev-{base_iface}", base_iface]
        for candidate in candidates:
            try:
                path = str(wpas.GetInterface(candidate))
                return candidate, path
            except dbus.DBusException:
                continue
        raise RuntimeError(
            f"wpa_supplicant interface not found for '{base_iface}' (tried {', '.join(candidates)})"
        )

    def _configure_p2p_device(self, p2p_path: str, freq_mhz: Optional[int], mcc: bool) -> None:
        obj = self.bus.get_object(WPAS_BUS_NAME, p2p_path)
        props = dbus.Interface(obj, DBUS_PROPS_IFACE)
        cfg = {
            "DeviceName": dbus.String(self._device_name[:32]),
            "PrimaryDeviceType": dbus.ByteArray(DISPLAY_PRIMARY_DEVICE_TYPE),
            "GOIntent": dbus.UInt32(max(0, min(15, int(self._go_intent)))),
            "PersistentReconnect": dbus.Boolean(True),
        }
        if freq_mhz and not mcc:
            # Keep P2P on the same non-DFS operating channel for single-channel radios
            reg_and_ch = _freq_to_reg_class_channel(freq_mhz)
            if reg_and_ch is not None:
                reg_class, channel = reg_and_ch
                cfg["OperRegClass"] = dbus.UInt32(reg_class)
                cfg["OperChannel"] = dbus.UInt32(channel)
                if reg_class == 81 and channel in (1, 6, 11):
                    cfg["ListenRegClass"] = dbus.UInt32(81)
                    cfg["ListenChannel"] = dbus.UInt32(channel)

        try:
            props.Set(WPAS_P2P_IFACE, "P2PDeviceConfig", dbus.Dictionary(cfg, signature="sv"))
        except dbus.DBusException as exc:
            self.log(f"P2PDeviceConfig partial fallback ({exc}); retrying DeviceName only")
            try:
                props.Set(
                    WPAS_P2P_IFACE,
                    "P2PDeviceConfig",
                    dbus.Dictionary({"DeviceName": dbus.String(self._device_name[:32])}, signature="sv"),
                )
            except dbus.DBusException as inner_exc:
                self.log(f"Warning: could not set P2PDeviceConfig: {inner_exc}")

    def start(self, cmd: dict) -> None:
        self.stop(emit_event=False)

        self._base_iface = cmd["iface"]
        self._device_name = cmd.get("device_name") or "Pardus Ekran"
        self._go_intent = int(cmd.get("go_intent", 14))
        self._wps_mode = cmd.get("wps_mode", "pbc")
        self._pin = str(cmd.get("pin", "")).strip()
        self._auto_accept = bool(cmd.get("auto_accept", True))
        self._autonomous_go = bool(cmd.get("autonomous_go", False))

        wlan_freq: Optional[int] = None
        mcc_supported = False
        for info in detect_wifi_interfaces():
            if info.ifname == self._base_iface:
                wlan_freq = info.active_freq_mhz
                mcc_supported = info.mcc_supported
                break

        try:
            p2p_iface_name, p2p_path = self._resolve_p2p_interface(self._base_iface)
        except Exception as exc:
            emit("error", message=str(exc))
            return

        self._p2p_iface_name = p2p_iface_name
        self._p2p_path = p2p_path
        self._active = True

        # Only unmanage `p2p-dev-*` in NetworkManager so regular Wi-Fi keeps working
        if is_p2p_managed_name(p2p_iface_name):
            try:
                changed = self.nm_guard.unmanage_p2p_interface(p2p_iface_name, remember_restore=True)
                self.log(
                    f"NetworkManager: '{p2p_iface_name}' P2P ayrıldı ({changed}); "
                    f"'{self._base_iface}' Wi-Fi bağlantısı korunuyor."
                )
            except dbus.DBusException as exc:
                self.log(f"NetworkManager P2P unmanage uyarısı: {exc}")

        self._subscribe_signals(p2p_path)
        self._set_wfd_ies(available=True, clear=False)
        self._configure_p2p_device(p2p_path, wlan_freq, mcc_supported)

        emit(
            "ready",
            p2p_iface=p2p_iface_name,
            nm_wifi_preserved=True,
            wlan_freq=wlan_freq,
            mcc_supported=mcc_supported,
        )

        if self._autonomous_go:
            self._start_autonomous_go(p2p_path, wlan_freq if not mcc_supported else None)
        else:
            self._start_listen(p2p_path)
            self._listen_timer_id = GLib.timeout_add_seconds(45, self._refresh_listen)

    def _subscribe_signals(self, p2p_path: str) -> None:
        self._unsubscribe_signals()
        self._signal_matches = [
            self.bus.add_signal_receiver(
                self._on_go_neg_request,
                signal_name="GONegotiationRequest",
                dbus_interface=WPAS_P2P_IFACE,
                path=p2p_path,
            ),
            self.bus.add_signal_receiver(
                self._on_prov_disc_pbc,
                signal_name="ProvisionDiscoveryPBCRequest",
                dbus_interface=WPAS_P2P_IFACE,
                path=p2p_path,
            ),
            self.bus.add_signal_receiver(
                self._on_prov_disc_display_pin,
                signal_name="ProvisionDiscoveryRequestDisplayPin",
                dbus_interface=WPAS_P2P_IFACE,
                path=p2p_path,
            ),
            self.bus.add_signal_receiver(
                self._on_prov_disc_enter_pin,
                signal_name="ProvisionDiscoveryRequestEnterPin",
                dbus_interface=WPAS_P2P_IFACE,
                path=p2p_path,
            ),
            self.bus.add_signal_receiver(
                self._on_group_started,
                signal_name="GroupStarted",
                dbus_interface=WPAS_P2P_IFACE,
                path=p2p_path,
            ),
            self.bus.add_signal_receiver(
                self._on_group_finished,
                signal_name="GroupFinished",
                dbus_interface=WPAS_P2P_IFACE,
                path=p2p_path,
            ),
            self.bus.add_signal_receiver(
                self._on_nm_device_added,
                signal_name="DeviceAdded",
                dbus_interface=NM_BUS_NAME,
                path=NM_ROOT_PATH,
            ),
        ]

    def _unsubscribe_signals(self) -> None:
        for match in self._signal_matches:
            try:
                match.remove()
            except Exception:
                pass
        self._signal_matches.clear()

    def _start_listen(self, p2p_path: str) -> None:
        obj = self.bus.get_object(WPAS_BUS_NAME, p2p_path)
        p2p = dbus.Interface(obj, WPAS_P2P_IFACE)
        try:
            p2p.Listen(dbus.Int32(60))
            emit("listening", device_name=self._device_name)
        except dbus.DBusException as exc:
            emit("error", message=f"P2P Listen failed: {exc}")

    def _refresh_listen(self) -> bool:
        if not self._active or not self._p2p_path or self._group_iface:
            return True
        try:
            obj = self.bus.get_object(WPAS_BUS_NAME, self._p2p_path)
            p2p = dbus.Interface(obj, WPAS_P2P_IFACE)
            p2p.Listen(dbus.Int32(60))
        except dbus.DBusException as exc:
            self.log(f"Listen yenileme hatası: {exc}")
        return True

    def _start_autonomous_go(self, p2p_path: str, freq_mhz: Optional[int]) -> None:
        obj = self.bus.get_object(WPAS_BUS_NAME, p2p_path)
        p2p = dbus.Interface(obj, WPAS_P2P_IFACE)
        args = {"persistent": dbus.Boolean(False)}
        if freq_mhz:
            args["frequency"] = dbus.UInt32(freq_mhz)
        try:
            p2p.GroupAdd(dbus.Dictionary(args, signature="sv"))
            self.log("Otonom P2P Grup (Autonomous GO) başlatıldı.")
            emit("listening", device_name=self._device_name)
        except dbus.DBusException as exc:
            emit("error", message=f"GroupAdd failed: {exc}")

    def _read_peer_info(self, peer_path: str) -> tuple[str, str, int]:
        mac = ""
        name = "Miracast Kaynağı"
        rtsp_port = DEFAULT_WFD_CONTROL_PORT
        try:
            peer_obj = self.bus.get_object(WPAS_BUS_NAME, str(peer_path))
            props = dbus.Interface(peer_obj, DBUS_PROPS_IFACE)
            all_props = props.GetAll(WPAS_PEER_IFACE)
            if "DeviceAddress" in all_props:
                raw_mac = bytes(all_props["DeviceAddress"])
                if len(raw_mac) == 6:
                    mac = ":".join(f"{b:02x}" for b in raw_mac)
            if "DeviceName" in all_props:
                name = str(all_props["DeviceName"]) or name
            if "WFDIEs" in all_props:
                info = decode_wfd_ies(bytes(all_props["WFDIEs"]))
                if info is not None:
                    rtsp_port = info.control_port
        except dbus.DBusException:
            pass
        return mac, name, rtsp_port

    def _handle_incoming_peer(self, peer_path: str, wps_method: str, pin: str = "") -> None:
        peer_str = str(peer_path)
        now = time.monotonic()
        last = self._recent_connect_attempts.get(peer_str, 0.0)
        if now - last < 3.0:
            return
        self._recent_connect_attempts[peer_str] = now

        mac, name, rtsp_port = self._read_peer_info(peer_str)
        self._last_peer_mac = mac or self._last_peer_mac
        self._last_peer_name = name
        self._last_peer_rtsp_port = rtsp_port
        self.log(f"Gelen bağlantı isteği: {name} ({mac}) [{wps_method}] port={rtsp_port}")

        if self._auto_accept:
            self.accept_peer(peer_str, wps_method=wps_method, pin=pin)
        else:
            emit(
                "peer_request",
                peer_path=peer_str,
                mac=mac,
                name=name,
                wps_method=wps_method,
                pin=pin,
            )

    def _on_prov_disc_pbc(self, peer_object) -> None:
        self._handle_incoming_peer(str(peer_object), "pbc")

    def _on_prov_disc_display_pin(self, peer_object, pin) -> None:
        self._handle_incoming_peer(str(peer_object), "keypad", str(pin))

    def _on_prov_disc_enter_pin(self, peer_object) -> None:
        self._handle_incoming_peer(str(peer_object), "display", self._pin or "12345670")

    def _on_go_neg_request(self, peer_object, dev_passwd_id, device_go_intent) -> None:
        passwd_id = int(dev_passwd_id)
        if passwd_id == 4:
            method = "pbc"
        elif passwd_id == 1:
            method = "display"
        elif passwd_id == 5:
            method = "keypad"
        else:
            method = self._wps_mode
        self._handle_incoming_peer(str(peer_object), method, self._pin)

    def accept_peer(self, peer_path: str, wps_method: str = "pbc", pin: str = "") -> None:
        if not self._p2p_path:
            return
        obj = self.bus.get_object(WPAS_BUS_NAME, self._p2p_path)
        p2p = dbus.Interface(obj, WPAS_P2P_IFACE)
        args = {
            "peer": dbus.ObjectPath(peer_path),
            "wps_method": dbus.String(wps_method),
            "go_intent": dbus.Int32(self._go_intent),
        }
        if pin and wps_method in ("pin", "display", "keypad"):
            args["pin"] = dbus.String(pin)
        try:
            res = p2p.Connect(dbus.Dictionary(args, signature="sv"))
            if isinstance(res, (str, dbus.String)) and str(res):
                emit("wps_pin", pin=str(res), peer_name=self._last_peer_name or "")
            self.log(f"P2P Connect başlatıldı: {peer_path} ({wps_method})")
        except dbus.DBusException as exc:
            emit("error", message=f"P2P Connect failed: {exc}")

    def reject_peer(self, peer_path: str) -> None:
        if not self._p2p_path:
            return
        try:
            obj = self.bus.get_object(WPAS_BUS_NAME, self._p2p_path)
            p2p = dbus.Interface(obj, WPAS_P2P_IFACE)
            p2p.Reject(dbus.ObjectPath(peer_path))
        except dbus.DBusException:
            pass

    def _on_nm_device_added(self, device_path) -> None:
        if not self._active:
            return
        try:
            dev_obj = self.bus.get_object(NM_BUS_NAME, str(device_path))
            props = dbus.Interface(dev_obj, DBUS_PROPS_IFACE)
            ifname = str(props.Get(NM_DEVICE_IFACE, "Interface"))
            if is_p2p_managed_name(ifname):
                props.Set(NM_DEVICE_IFACE, "Managed", dbus.Boolean(False))
                self.log(f"NetworkManager: yeni P2P grup arayüzü '{ifname}' ayrıldı.")
        except dbus.DBusException:
            pass

    def _on_group_started(self, properties) -> None:
        iface_obj_path = str(properties.get("interface_object", ""))
        role = str(properties.get("role", "GO"))
        group_obj_path = str(properties.get("group_object", ""))
        if not iface_obj_path:
            return

        iface_obj = self.bus.get_object(WPAS_BUS_NAME, iface_obj_path)
        props = dbus.Interface(iface_obj, DBUS_PROPS_IFACE)
        group_iface = str(props.Get(WPAS_IFACE, "Ifname"))

        self._group_iface = group_iface
        self._group_iface_path = iface_obj_path
        self._group_role = role
        self._peer_announced = False

        if group_obj_path:
            try:
                match = self.bus.add_signal_receiver(
                    self._on_peer_joined,
                    signal_name="PeerJoined",
                    dbus_interface=WPAS_GROUP_IFACE,
                    path=group_obj_path,
                )
                self._signal_matches.append(match)
            except dbus.DBusException:
                pass

        if is_p2p_managed_name(group_iface):
            try:
                self.nm_guard.unmanage_p2p_interface(group_iface, remember_restore=False)
            except dbus.DBusException:
                pass

        self._set_wfd_ies(available=False, clear=False)

        if role.upper() == "GO":
            self._setup_go_network(group_iface, iface_obj_path)
        else:
            self._setup_client_network(group_iface)

    def _on_peer_joined(self, peer_object) -> None:
        mac, name, rtsp_port = self._read_peer_info(str(peer_object))
        if mac:
            self._last_peer_mac = mac
        if name:
            self._last_peer_name = name
        if rtsp_port:
            self._last_peer_rtsp_port = rtsp_port
        self.log(f"Gruba katılan cihaz: {self._last_peer_name} ({self._last_peer_mac}) port={rtsp_port}")

    def _setup_go_network(self, group_iface: str, iface_obj_path: str) -> None:
        subprocess.run(["ip", "link", "set", group_iface, "up"], check=False)
        subprocess.run(["ip", "addr", "replace", GO_IP_CIDR, "dev", group_iface], check=False)

        emit("group_started", group_iface=group_iface, role="GO", local_ip=GO_IP)

        if self._autonomous_go:
            try:
                wps_obj = self.bus.get_object(WPAS_BUS_NAME, iface_obj_path)
                wps = dbus.Interface(wps_obj, WPAS_WPS_IFACE)
                wps_args = {"Role": dbus.String("registrar"), "Type": dbus.String("pbc")}
                wps.Start(dbus.Dictionary(wps_args, signature="sv"))
            except dbus.DBusException as exc:
                self.log(f"Autonomous GO WPS PBC uyarısı: {exc}")

        self._stop_dhcp_procs()
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="pardus-wfd-")
        self._lease_file = Path(self._tmp_dir.name) / "dnsmasq.leases"
        self._lease_file.touch()

        dnsmasq_bin = find_executable("dnsmasq")
        if dnsmasq_bin:
            self._dnsmasq_proc = subprocess.Popen(
                [
                    dnsmasq_bin,
                    "--keep-in-foreground",
                    "--port=0",
                    f"--interface={group_iface}",
                    "--bind-interfaces",
                    "--except-interface=lo",
                    f"--dhcp-range={DHCP_START},{DHCP_END},255.255.255.0,12h",
                    f"--dhcp-leasefile={self._lease_file}",
                    "--dhcp-authoritative",
                    "--no-hosts",
                    "--no-resolv",
                    "--pid-file=",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.log(f"DHCP sunucusu başlatıldı ({group_iface} -> {GO_IP}).")
        else:
            emit("error", message="dnsmasq bulunamadı; DHCP sunucusu başlatılamadı.")
            return

        self._lease_timer_id = GLib.timeout_add(300, self._poll_go_peer_ip, time.monotonic() + 30.0)

    def _poll_go_peer_ip(self, deadline: float) -> bool:
        if not self._active or not self._group_iface or self._peer_announced:
            return False

        peer_ip: Optional[str] = None
        if self._lease_file and self._lease_file.is_file():
            peer_ip = parse_dnsmasq_leases(
                self._lease_file.read_text(encoding="utf-8", errors="ignore"),
                preferred_mac=self._last_peer_mac,
            )
        if peer_ip is None:
            neigh = subprocess.run(
                ["ip", "-4", "neigh", "show", "dev", self._group_iface],
                capture_output=True,
                text=True,
                check=False,
            )
            if neigh.returncode == 0:
                peer_ip = parse_ip_neigh(neigh.stdout, preferred_mac=self._last_peer_mac)

        if peer_ip:
            self._peer_announced = True
            self._lease_timer_id = None
            emit(
                "peer_ready",
                source_ip=peer_ip,
                rtsp_port=self._last_peer_rtsp_port,
                peer_name=self._last_peer_name or "Miracast Kaynağı",
                peer_mac=self._last_peer_mac or "",
            )
            return False

        if time.monotonic() >= deadline:
            self._lease_timer_id = None
            emit("error", message="Kaynak cihaz DHCP üzerinden IP adresi almadı (zaman aşımı).")
            return False
        return True

    def _setup_client_network(self, group_iface: str) -> None:
        subprocess.run(["ip", "link", "set", group_iface, "up"], check=False)
        emit("group_started", group_iface=group_iface, role="client", local_ip="")

        dhclient_bin = find_executable("dhclient", "udhcpc", "dhcpcd")
        if dhclient_bin is None:
            emit("error", message="DHCP istemcisi (dhclient/udhcpc/dhcpcd) bulunamadı.")
            return

        self._tmp_dir = tempfile.TemporaryDirectory(prefix="pardus-wfd-cli-")
        if os.path.basename(dhclient_bin) == "dhclient":
            cmd = [
                dhclient_bin,
                "-1",
                "-pf",
                str(Path(self._tmp_dir.name) / "dhclient.pid"),
                "-lf",
                str(Path(self._tmp_dir.name) / "dhclient.leases"),
                group_iface,
            ]
        elif os.path.basename(dhclient_bin) == "udhcpc":
            cmd = [dhclient_bin, "-n", "-q", "-i", group_iface]
        else:
            cmd = [dhclient_bin, "-1", group_iface]

        self._dhcp_client_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._lease_timer_id = GLib.timeout_add(300, self._poll_client_gateway, time.monotonic() + 25.0)

    def _poll_client_gateway(self, deadline: float) -> bool:
        if not self._active or not self._group_iface or self._peer_announced:
            return False

        route = subprocess.run(
            ["ip", "-4", "route", "show", "dev", self._group_iface],
            capture_output=True,
            text=True,
            check=False,
        )
        gw_ip: Optional[str] = None
        if route.returncode == 0:
            match = re.search(r"default\s+via\s+(\d+\.\d+\.\d+\.\d+)", route.stdout)
            if match:
                gw_ip = match.group(1)

        if gw_ip:
            self._peer_announced = True
            self._lease_timer_id = None
            emit(
                "peer_ready",
                source_ip=gw_ip,
                rtsp_port=self._last_peer_rtsp_port,
                peer_name=self._last_peer_name or "Miracast Kaynağı",
                peer_mac=self._last_peer_mac or "",
            )
            return False

        if time.monotonic() >= deadline:
            self._lease_timer_id = None
            emit("error", message="P2P grup ağından IP/ağ geçidi alınamadı.")
            return False
        return True

    def _on_group_finished(self, properties) -> None:
        self._cleanup_group_resources()
        emit("group_finished", reason="peer_disconnected")
        if self._active and self._p2p_path:
            self._set_wfd_ies(available=True, clear=False)
            if not self._autonomous_go:
                self._start_listen(self._p2p_path)

    def _stop_dhcp_procs(self) -> None:
        for attr in ("_dnsmasq_proc", "_dhcp_client_proc"):
            proc = getattr(self, attr)
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                setattr(self, attr, None)
        if self._tmp_dir is not None:
            try:
                self._tmp_dir.cleanup()
            except Exception:
                pass
            self._tmp_dir = None
        self._lease_file = None

    def _cleanup_group_resources(self) -> None:
        if self._lease_timer_id is not None:
            GLib.source_remove(self._lease_timer_id)
            self._lease_timer_id = None
        self._stop_dhcp_procs()
        self._group_iface = None
        self._group_iface_path = None
        self._group_role = None
        self._peer_announced = False

    def stop(self, emit_event: bool = True) -> None:
        self._active = False
        if self._listen_timer_id is not None:
            GLib.source_remove(self._listen_timer_id)
            self._listen_timer_id = None

        if self._p2p_path and self._group_iface_path:
            try:
                obj = self.bus.get_object(WPAS_BUS_NAME, self._p2p_path)
                p2p = dbus.Interface(obj, WPAS_P2P_IFACE)
                p2p.GroupRemove(dbus.ObjectPath(self._group_iface_path))
            except dbus.DBusException:
                pass

        if self._p2p_path:
            try:
                obj = self.bus.get_object(WPAS_BUS_NAME, self._p2p_path)
                p2p = dbus.Interface(obj, WPAS_P2P_IFACE)
                p2p.StopFind()
            except dbus.DBusException:
                pass

        self._cleanup_group_resources()

        try:
            self._set_wfd_ies(available=False, clear=True)
        except dbus.DBusException:
            pass

        self._unsubscribe_signals()
        self.nm_guard.restore()
        self._p2p_path = None
        self._p2p_iface_name = None

        if emit_event:
            emit("stopped")

    def handle_command(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            cmd = json.loads(line)
        except json.JSONDecodeError as exc:
            self.log(f"Geçersiz JSON komut: {exc}")
            return

        action = cmd.get("cmd")
        if action == "start":
            self.start(cmd)
        elif action == "accept_peer":
            self.accept_peer(
                cmd["peer_path"],
                wps_method=cmd.get("wps_method", "pbc"),
                pin=cmd.get("pin", ""),
            )
        elif action == "reject_peer":
            self.reject_peer(cmd["peer_path"])
        elif action == "set_session_busy":
            try:
                self._set_wfd_ies(available=not bool(cmd.get("busy", False)), clear=False)
            except dbus.DBusException:
                pass
        elif action == "stop":
            self.stop()
        elif action == "quit":
            self.stop()
            self.loop.quit()


def _freq_to_reg_class_channel(freq_mhz: int) -> Optional[tuple[int, int]]:
    """
    Map an active Wi-Fi frequency to `(operating_class, channel)` ONLY for
    non-DFS channels allowed for P2P-GO operation (skipping 5 GHz DFS 52-144).
    """
    if 2412 <= freq_mhz <= 2462:
        return (81, (freq_mhz - 2407) // 5)
    if freq_mhz in (5180, 5200, 5220, 5240):
        return (115, (freq_mhz - 5000) // 5)
    if freq_mhz in (5745, 5765, 5785, 5805, 5825):
        return (124, (freq_mhz - 5000) // 5)
    return None


def main() -> int:
    DBusGMainLoop(set_as_default=True)
    loop = GLib.MainLoop()
    daemon = WfdP2pDaemon(loop)
    stdin_fd = sys.stdin.fileno()
    os.set_blocking(stdin_fd, False)
    stdin_buf = bytearray()

    def _on_stdin(source, condition):
        if condition & (GLib.IO_IN | GLib.IO_PRI):
            try:
                chunk = os.read(stdin_fd, 4096)
            except BlockingIOError:
                return True
            if not chunk:
                daemon.stop()
                loop.quit()
                return False
            stdin_buf.extend(chunk)
            while b"\n" in stdin_buf:
                idx = stdin_buf.index(b"\n")
                raw_line = bytes(stdin_buf[:idx]).decode("utf-8", errors="replace")
                del stdin_buf[: idx + 1]
                daemon.handle_command(raw_line)
        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            daemon.stop()
            loop.quit()
            return False
        return True

    GLib.io_add_watch(
        stdin_fd,
        GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
        _on_stdin,
    )

    def _handle_sig(_signum, _frame):
        daemon.stop()
        loop.quit()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    try:
        loop.run()
    finally:
        daemon.stop(emit_event=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
