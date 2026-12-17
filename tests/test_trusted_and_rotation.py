"""Unit tests for ETAP classroom TrustedDeviceStore and media rotation."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from media.gstreamer_sink import MiracastMediaSink
from wfd.trusted_devices import TrustedDeviceStore


def test_trusted_device_store_persistence_and_mac_normalization(tmp_path):
    cfg = tmp_path / "trusted_devices.json"
    store = TrustedDeviceStore(path=cfg)
    assert store.list_all() == {}

    store.add("AA:BB:CC:11:22:33", "Hoca Telefonu")
    assert store.is_trusted("aa:bb:cc:11:22:33") is True
    assert store.is_trusted("AA:BB:CC:11:22:33") is True

    reloaded = TrustedDeviceStore(path=cfg)
    assert reloaded.is_trusted("aa:bb:cc:11:22:33") is True
    assert reloaded.list_all() == {"aa:bb:cc:11:22:33": "Hoca Telefonu"}

    reloaded.remove("AA:BB:CC:11:22:33")
    assert reloaded.is_trusted("aa:bb:cc:11:22:33") is False


def test_media_sink_rotation_cycles():
    sink = MiracastMediaSink(headless=True)
    assert sink.rotate_cw() == 90
    assert sink.rotate_cw() == 180
    assert sink.rotate_cw() == 270
    assert sink.rotate_cw() == 0
    sink.reset_rotation()
    assert sink.rotate_cw() == 90
