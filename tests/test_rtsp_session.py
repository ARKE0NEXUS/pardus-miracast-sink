"""Integration tests for the Miracast Reverse-RTSP M1-M16 state machine."""

from pathlib import Path
import socket
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wfd.rtsp_session import (
    RtspBufferParser,
    RtspState,
    WfdRtspSession,
    WfdSessionConfig,
    format_rtsp_request,
    format_rtsp_response,
    parse_wfd_parameters,
)


def test_rtsp_buffer_parser_handles_fragmentation_and_coalescing():
    parser = RtspBufferParser()
    msg1 = format_rtsp_request("OPTIONS", "*", 1)
    msg2 = format_rtsp_request("SET_PARAMETER", "rtsp://localhost/wfd1.0", 2, body="wfd_trigger_method: SETUP\r\n")
    combined = msg1 + msg2

    # Feed 7 bytes at a time
    parsed = []
    for i in range(0, len(combined), 7):
        parsed.extend(parser.feed(combined[i : i + 7]))

    assert len(parsed) == 2
    assert parsed[0].method == "OPTIONS"
    assert parsed[0].cseq == "1"
    assert parsed[1].method == "SET_PARAMETER"
    assert "wfd_trigger_method: SETUP" in parsed[1].body


def test_full_m1_through_m7_keepalive_idr_and_teardown():
    """Simulate a real Android/Windows WFD Source over localhost TCP."""
    events = {"prepared_port": None, "streaming_info": None, "received": [], "idr_seen": threading.Event(), "teardown_seen": threading.Event()}

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    rtsp_port = srv.getsockname()[1]

    def fake_source():
        conn, _addr = srv.accept()
        conn.settimeout(5.0)
        parser = RtspBufferParser()
        try:
            # M1: Source sends OPTIONS
            conn.sendall(format_rtsp_request("OPTIONS", "*", 10, headers={"Require": "org.wfa.wfd1.0"}))

            got_m1_resp = False
            got_m2_req = False
            while not (got_m1_resp and got_m2_req):
                for m in parser.feed(conn.recv(4096)):
                    events["received"].append(m)
                    if m.is_response and m.cseq == "10":
                        got_m1_resp = True
                    elif m.method == "OPTIONS":
                        got_m2_req = True
                        conn.sendall(format_rtsp_response(m.cseq, headers={"Public": "org.wfa.wfd1.0, SETUP, PLAY, TEARDOWN, GET_PARAMETER, SET_PARAMETER"}))

            # M3: Source queries Sink capabilities
            conn.sendall(
                format_rtsp_request(
                    "GET_PARAMETER",
                    "rtsp://localhost/wfd1.0",
                    11,
                    body="wfd_video_formats\r\nwfd_audio_codecs\r\nwfd_client_rtp_ports\r\nwfd_idr_request_capability\r\n",
                )
            )
            m3_resp = None
            while m3_resp is None:
                for m in parser.feed(conn.recv(4096)):
                    if m.is_response and m.cseq == "11":
                        m3_resp = m
            params = parse_wfd_parameters(m3_resp.body)
            assert "wfd_video_formats" in params
            assert "wfd_audio_codecs" in params
            assert "19555" in params["wfd_client_rtp_ports"]

            # M4: Source configures stream
            conn.sendall(
                format_rtsp_request(
                    "SET_PARAMETER",
                    "rtsp://localhost/wfd1.0",
                    12,
                    body=(
                        "wfd_video_formats: 00 00 02 10 00000100 00000000 00000000 00 0000 0000 00 none none\r\n"
                        "wfd_audio_codecs: AAC 00000001 00\r\n"
                        f"wfd_presentation_URL: rtsp://127.0.0.1:{rtsp_port}/wfd1.0/streamid=0 none\r\n"
                        "wfd_client_rtp_ports: RTP/AVP/UDP;unicast 19555 0 mode=play\r\n"
                    ),
                )
            )
            m4_resp = None
            while m4_resp is None:
                for m in parser.feed(conn.recv(4096)):
                    if m.is_response and m.cseq == "12":
                        m4_resp = m
            assert m4_resp.status_code == 200

            # M5: Source triggers SETUP
            conn.sendall(
                format_rtsp_request(
                    "SET_PARAMETER",
                    "rtsp://localhost/wfd1.0",
                    13,
                    body="wfd_trigger_method: SETUP\r\n",
                )
            )
            # Expect M5 200 OK and M6 SETUP
            m6_req = None
            while m6_req is None:
                for m in parser.feed(conn.recv(4096)):
                    if m.method == "SETUP":
                        m6_req = m
            conn.sendall(
                format_rtsp_response(
                    m6_req.cseq,
                    headers={
                        "Session": "87654321;timeout=60",
                        "Transport": "RTP/AVP/UDP;unicast;client_port=19555;server_port=50010",
                    },
                )
            )

            # Expect M7 PLAY
            m7_req = None
            while m7_req is None:
                for m in parser.feed(conn.recv(4096)):
                    if m.method == "PLAY":
                        m7_req = m
            assert m7_req.headers.get("session") == "87654321"
            conn.sendall(format_rtsp_response(m7_req.cseq, headers={"Session": "87654321"}))

            # M16 Keepalive
            conn.sendall(format_rtsp_request("GET_PARAMETER", "rtsp://localhost/wfd1.0", 14, headers={"Session": "87654321"}))
            keepalive_ok = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not (
                keepalive_ok and events["idr_seen"].is_set() and events["teardown_seen"].is_set()
            ):
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    break
                if not data:
                    break
                for m in parser.feed(data):
                    if m.is_response and m.cseq == "14" and m.status_code == 200:
                        keepalive_ok = True
                    elif m.method == "SET_PARAMETER" and "wfd_idr_request" in m.body:
                        conn.sendall(format_rtsp_response(m.cseq))
                        events["idr_seen"].set()
                    elif m.method == "TEARDOWN":
                        events["teardown_seen"].set()
                        try:
                            conn.sendall(format_rtsp_response(m.cseq))
                        except OSError:
                            pass
            assert keepalive_ok
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=fake_source, daemon=True)
    t.start()

    streaming_ev = threading.Event()
    session = WfdRtspSession(
        source_ip="127.0.0.1",
        rtsp_port=rtsp_port,
        config=WfdSessionConfig(rtp_port=19555, video_preset="1080p60", audio_mode="aac"),
        on_prepare_media=lambda port: events.__setitem__("prepared_port", port),
        on_streaming=lambda info: (
            events.__setitem__("streaming_info", info),
            streaming_ev.set(),
        ),
    )
    session.start()

    assert streaming_ev.wait(timeout=5.0)
    assert events["prepared_port"] == 19555
    assert events["streaming_info"].session_id == "87654321"
    assert events["streaming_info"].video_format == "1920x1080@60p (H.264 High)"
    assert events["streaming_info"].server_port == 50010
    assert session.state == RtspState.STREAMING

    session.request_idr()
    assert events["idr_seen"].wait(timeout=3.0)

    session.stop()
    assert events["teardown_seen"].wait(timeout=3.0)
    t.join(timeout=2.0)
