"""Unit tests for NetworkManager coexistence, iw parsing, and lease parsing."""

from pathlib import Path
import sys
import types

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from p2p.nm_coexistence import (
    NM_DEVICE_IFACE,
    NmCoexistenceGuard,
    is_p2p_managed_name,
    parse_iw_dev_output,
    parse_iw_phy_capabilities,
    parse_nmcli_device_status,
)
from p2p.wfd_p2p_daemon import (
    _freq_to_reg_class_channel,
    parse_dnsmasq_leases,
    parse_ip_neigh,
)


def test_p2p_interface_name_guard():
    assert is_p2p_managed_name("p2p-dev-wlp2s0") is True
    assert is_p2p_managed_name("p2p-wlp2s0-0") is True
    assert is_p2p_managed_name("wlan0") is False
    assert is_p2p_managed_name("wlp2s0") is False
    assert is_p2p_managed_name("eth0") is False

    guard = NmCoexistenceGuard(bus=object())
    with pytest.raises(ValueError):
        guard.unmanage_p2p_interface("wlp2s0")


def test_parse_iw_dev_and_phy_capabilities():
    iw_dev = """
phy#0
\tUnnamed/non-netdev interface
\t\twdev 0x2
\t\taddr 02:11:22:33:44:55
\t\ttype P2P-device
\tInterface wlp2s0
\t\tifindex 3
\t\twdev 0x1
\t\taddr aa:bb:cc:dd:ee:ff
\t\ttype managed
\t\tchannel 36 (5180 MHz), width: 80 MHz, center1: 5210 MHz
"""
    parsed = parse_iw_dev_output(iw_dev)
    assert "wlp2s0" in parsed
    assert parsed["wlp2s0"]["phy"] == "phy0"
    assert parsed["wlp2s0"]["freq"] == 5180

    phy_single = """
\tSupported interface modes:
\t\t * managed
\t\t * AP
\t\t * P2P-client
\t\t * P2P-GO
\tvalid interface combinations:
\t\t * #{ managed } <= 1, #{ AP, P2P-client, P2P-GO } <= 1,
\t\t   total <= 2, #channels <= 1
"""
    assert parse_iw_phy_capabilities(phy_single) == (True, False)

    phy_mcc = """
\tSupported interface modes:
\t\t * managed
\t\t * P2P-client
\t\t * P2P-GO
\tvalid interface combinations:
\t\t * #{ managed } <= 1, #{ P2P-client, P2P-GO } <= 1,
\t\t   total <= 2, #channels <= 2
"""
    assert parse_iw_phy_capabilities(phy_mcc) == (True, True)


def test_parse_nmcli_and_lease_outputs():
    nmcli_out = "wlp2s0:wifi:connected\np2p-dev-wlp2s0:wifi-p2p:disconnected\n"
    assert parse_nmcli_device_status(nmcli_out) == [
        ("wlp2s0", "wifi", "connected"),
        ("p2p-dev-wlp2s0", "wifi-p2p", "disconnected"),
    ]

    leases = (
        "1734460000 aa:bb:cc:11:22:33 192.168.49.15 android-phone *\n"
        "1734460000 dd:ee:ff:44:55:66 192.168.49.10 galaxy-s24 *\n"
    )
    assert parse_dnsmasq_leases(leases, preferred_mac="DD:EE:FF:44:55:66") == "192.168.49.10"
    assert parse_dnsmasq_leases(leases) == "192.168.49.15"

    neigh = "192.168.49.1 dev p2p-wlp2s0-0 lladdr 11:22:33:44:55:66 REACHABLE\n192.168.49.22 lladdr aa:bb:cc:11:22:33 REACHABLE\n"
    assert parse_ip_neigh(neigh, preferred_mac="aa:bb:cc:11:22:33") == "192.168.49.22"


def test_nm_coexistence_guard_unmanages_and_restores_p2p_only(monkeypatch):
    state = {"managed": {"/org/freedesktop/NetworkManager/Devices/9": True}}

    class FakeBus:
        def get_object(self, _name, path):
            return path

    class FakeInterface:
        def __init__(self, path, iface):
            self.path = path
            self.iface = iface

        def GetDeviceByIpIface(self, ifname):
            if ifname == "p2p-dev-wlp2s0":
                return "/org/freedesktop/NetworkManager/Devices/9"
            raise FakeDBusException("not found")

        def Get(self, iface, prop):
            assert iface == NM_DEVICE_IFACE and prop == "Managed"
            return state["managed"][self.path]

        def Set(self, iface, prop, val):
            assert iface == NM_DEVICE_IFACE and prop == "Managed"
            state["managed"][self.path] = bool(val)

    class FakeDBusException(Exception):
        pass

    fake_dbus = types.SimpleNamespace(
        Interface=FakeInterface,
        Boolean=bool,
        DBusException=FakeDBusException,
    )
    monkeypatch.setitem(sys.modules, "dbus", fake_dbus)

    guard = NmCoexistenceGuard(bus=FakeBus())
    assert guard.unmanage_p2p_interface("p2p-dev-wlp2s0") is True
    assert state["managed"]["/org/freedesktop/NetworkManager/Devices/9"] is False

    guard.restore()
    assert state["managed"]["/org/freedesktop/NetworkManager/Devices/9"] is True


def test_freq_to_reg_class_skips_dfs_channels():
    assert _freq_to_reg_class_channel(2437) == (81, 6)
    assert _freq_to_reg_class_channel(5180) == (115, 36)
    assert _freq_to_reg_class_channel(5745) == (124, 149)
    # 5 GHz DFS channel (e.g. ch 52 / 5260 MHz, ch 100 / 5500 MHz) must return None
    assert _freq_to_reg_class_channel(5260) is None
    assert _freq_to_reg_class_channel(5500) is None
