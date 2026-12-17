"""End-to-end WFD RTSP + GStreamer loopback and GTK UI smoke tests."""

import os
from pathlib import Path
import socket
import sys
import threading
import time

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "src"))

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gst, Gtk

Gst.init(None)

from media.gstreamer_sink import MiracastMediaSink
from wfd.rtsp_session import (
    RtspBufferParser,
    WfdRtspSession,
    WfdSessionConfig,
    format_rtsp_request,
    format_rtsp_response,
)


def _free_udp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_e2e_rtsp_plus_gstreamer_h264_mpegts_loopback():
    """Verify RTSP M1-M7 triggers live RTP/MPEG-TS H.264 decoding end-to-end."""
    needed = ("udpsrc", "rtpjitterbuffer", "rtpmp2tdepay", "tsdemux", "mpegtsmux", "rtpmp2tpay")
    missing = [name for name in needed if Gst.ElementFactory.find(name) is None]
    if missing:
        pytest.skip(f"Missing GStreamer plugins: {', '.join(missing)}")

    enc_name = next(
        (name for name in ("x264enc", "openh264enc", "avenc_h264") if Gst.ElementFactory.find(name) is not None),
        None,
    )
    if enc_name is None:
        pytest.skip("No H.264 encoder plugin available")

    rtp_port = _free_udp_port()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    rtsp_port = srv.getsockname()[1]

    sender_holder = {"pipe": None}
    sink = MiracastMediaSink(latency_ms=10, headless=True)
    resolutions = []
    sink._on_resolution = lambda w, h: resolutions.append((w, h))

    def fake_wfd_source():
        conn, _ = srv.accept()
        conn.settimeout(6.0)
        parser = RtspBufferParser()
        try:
            conn.sendall(format_rtsp_request("OPTIONS", "*", 1))
            got_m2 = False
            while not got_m2:
                for m in parser.feed(conn.recv(4096)):
                    if m.method == "OPTIONS":
                        conn.sendall(format_rtsp_response(m.cseq))
                        got_m2 = True

            conn.sendall(
                format_rtsp_request(
                    "GET_PARAMETER",
                    "rtsp://localhost/wfd1.0",
                    2,
                    body="wfd_video_formats\r\nwfd_audio_codecs\r\nwfd_client_rtp_ports\r\n",
                )
            )
            while True:
                msgs = parser.feed(conn.recv(4096))
                if any(m.is_response and m.cseq == "2" for m in msgs):
                    break

            conn.sendall(
                format_rtsp_request(
                    "SET_PARAMETER",
                    "rtsp://localhost/wfd1.0",
                    3,
                    body=(
                        "wfd_video_formats: 00 00 01 04 00000040 00000000 00000000 00 0000 0000 00 none none\r\n"
                        f"wfd_presentation_URL: rtsp://127.0.0.1:{rtsp_port}/wfd1.0/streamid=0 none\r\n"
                        f"wfd_client_rtp_ports: RTP/AVP/UDP;unicast {rtp_port} 0 mode=play\r\n"
                    ),
                )
            )
            while True:
                msgs = parser.feed(conn.recv(4096))
                if any(m.is_response and m.cseq == "3" for m in msgs):
                    break

            conn.sendall(
                format_rtsp_request(
                    "SET_PARAMETER",
                    "rtsp://localhost/wfd1.0",
                    4,
                    body="wfd_trigger_method: SETUP\r\n",
                )
            )
            m6 = None
            while m6 is None:
                for m in parser.feed(conn.recv(4096)):
                    if m.method == "SETUP":
                        m6 = m
            conn.sendall(
                format_rtsp_response(
                    m6.cseq,
                    headers={
                        "Session": "11223344",
                        "Transport": f"RTP/AVP/UDP;unicast;client_port={rtp_port};server_port=40000",
                    },
                )
            )

            m7 = None
            while m7 is None:
                for m in parser.feed(conn.recv(4096)):
                    if m.method == "PLAY":
                        m7 = m
            conn.sendall(format_rtsp_response(m7.cseq, headers={"Session": "11223344"}))

            # Start real RTP MPEG-TS stream on M7 PLAY
            enc_props = "tune=zerolatency speed-preset=ultrafast" if enc_name == "x264enc" else ""
            sender_str = (
                f"videotestsrc is-live=true num-buffers=30 ! "
                f"video/x-raw,width=320,height=240,framerate=15/1 ! "
                f"videoconvert ! {enc_name} {enc_props} ! h264parse ! "
                f"mpegtsmux ! rtpmp2tpay ! udpsink host=127.0.0.1 port={rtp_port}"
            )
            sender = Gst.parse_launch(sender_str)
            sender_holder["pipe"] = sender
            sender.set_state(Gst.State.PLAYING)

            while True:
                data = conn.recv(4096)
                if not data:
                    break
                for m in parser.feed(data):
                    if m.method == "TEARDOWN":
                        conn.sendall(format_rtsp_response(m.cseq))
                        return
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=fake_wfd_source, daemon=True)
    t.start()

    streaming_ev = threading.Event()
    session = WfdRtspSession(
        source_ip="127.0.0.1",
        rtsp_port=rtsp_port,
        config=WfdSessionConfig(rtp_port=rtp_port),
        on_prepare_media=lambda p: sink.prepare(p),
        on_streaming=lambda _info: streaming_ev.set(),
    )
    session.start()

    try:
        assert streaming_ev.wait(timeout=6.0)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if sink.packets_received >= 5 and (320, 240) in resolutions:
                break
            time.sleep(0.1)

        assert sink.packets_received >= 5
        assert (320, 240) in resolutions
    finally:
        session.stop()
        if sender_holder["pipe"] is not None:
            sender_holder["pipe"].set_state(Gst.State.NULL)
        sink.stop()
        t.join(timeout=2.0)


def test_glade_ui_and_main_window_smoke():
    """Verify MainWindow.glade loads and MainWindow instantiates cleanly under X11/Xvfb."""
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        pytest.skip("No DISPLAY available for GTK window smoke test")

    from MainWindow import MainWindow

    app = Gtk.Application(application_id="tr.org.pardus.miracast-sink.test")
    assert Gtk.init_check()[0] is True
    builder = Gtk.Builder()
    builder.add_from_file(str(ROOT_DIR / "ui" / "MainWindow.glade"))
    assert builder.get_object("main_window") is not None
    assert builder.get_object("main_stack") is not None

    win = MainWindow(app)
    assert win.window is not None
    assert win.setup_root is not None
    assert win.touch_hud_revealer is not None
    assert win.policy_combo.get_active_id() == "ask_or_trusted"
    win._stop_all()
    win.window.destroy()
