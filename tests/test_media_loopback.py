"""Live GStreamer RTP/MPEG-TS loopback test for MiracastMediaSink."""

from pathlib import Path
import socket
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import Gst

Gst.init(None)

from media.gstreamer_sink import MiracastMediaSink


def _free_udp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_gstreamer_mpegts_rtp_loopback():
    needed = ("udpsrc", "rtpjitterbuffer", "rtpmp2tdepay", "tsdemux", "mpegtsmux", "rtpmp2tpay")
    missing = [name for name in needed if Gst.ElementFactory.find(name) is None]
    if missing:
        pytest.skip(f"Missing GStreamer plugins: {', '.join(missing)}")

    enc_name = next(
        (name for name in ("x264enc", "openh264enc", "avenc_h264") if Gst.ElementFactory.find(name) is not None),
        None,
    )
    if enc_name is None:
        pytest.skip("No H.264 encoder plugin available for loopback sender")

    port = _free_udp_port()
    resolutions = []
    errors = []

    sink = MiracastMediaSink(
        latency_ms=10,
        headless=True,
        on_resolution=lambda w, h: resolutions.append((w, h)),
        on_error=lambda e: errors.append(e),
    )
    sink.prepare(port)

    enc_props = "tune=zerolatency speed-preset=ultrafast" if enc_name == "x264enc" else ""
    sender_str = (
        f"videotestsrc is-live=true num-buffers=25 ! "
        f"video/x-raw,width=320,height=240,framerate=15/1 ! "
        f"videoconvert ! {enc_name} {enc_props} ! h264parse ! "
        f"mpegtsmux ! rtpmp2tpay ! udpsink host=127.0.0.1 port={port}"
    )
    sender = Gst.parse_launch(sender_str)
    sender.set_state(Gst.State.PLAYING)

    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if sink.packets_received >= 5 and resolutions:
                break
            time.sleep(0.1)

        assert not errors
        assert sink.packets_received >= 5
        assert sink.bytes_received > 0
        assert (320, 240) in resolutions
    finally:
        sender.set_state(Gst.State.NULL)
        sink.stop()
