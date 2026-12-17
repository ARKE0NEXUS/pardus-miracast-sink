"""Unit tests for Wi-Fi Display Information Elements and parameter codecs."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wfd.wfd_ie import (
    DEFAULT_WFD_CONTROL_PORT,
    WfdDeviceType,
    build_wfd_audio_codecs,
    build_wfd_video_formats,
    decode_wfd_ies,
    describe_video_format,
    encode_wfd_ies,
    parse_wfd_client_rtp_ports,
    parse_wfd_presentation_url,
)


def test_encode_and_decode_primary_sink_wfd_ies():
    raw = encode_wfd_ies(
        device_type=WfdDeviceType.PRIMARY_SINK,
        available=True,
        control_port=7236,
        max_throughput_mbps=300,
    )
    info = decode_wfd_ies(raw)
    assert info is not None
    assert info.device_type == WfdDeviceType.PRIMARY_SINK
    assert info.is_sink is True
    assert info.is_source is False
    assert info.session_available is True
    assert info.control_port == 7236
    assert info.max_throughput_mbps == 300


def test_decode_wfd_ies_strips_vendor_ie_header():
    subelems = encode_wfd_ies(
        device_type=WfdDeviceType.SOURCE,
        available=True,
        control_port=8554,
        max_throughput_mbps=150,
        include_extended_cap=False,
    )
    vendor_ie = bytes([0xDD, 4 + len(subelems), 0x50, 0x6F, 0x9A, 0x0A]) + subelems
    info = decode_wfd_ies(vendor_ie)
    assert info is not None
    assert info.is_source is True
    assert info.control_port == 8554
    assert info.max_throughput_mbps == 150


def test_busy_sink_bit():
    raw = encode_wfd_ies(available=False)
    info = decode_wfd_ies(raw)
    assert info is not None
    assert info.session_available is False
    assert info.control_port == DEFAULT_WFD_CONTROL_PORT


def test_video_and_audio_formats_encoding_and_description():
    fmt_1080p60 = build_wfd_video_formats("1080p60")
    assert fmt_1080p60.startswith("40 00 02 10 0001FFFF")
    assert ", 01 10 0001FFFF" in fmt_1080p60

    fmt_720p60 = build_wfd_video_formats("720p60")
    assert fmt_720p60.startswith("30 00 02 04")

    assert build_wfd_audio_codecs("aac") == "AAC 00000001 00"
    assert build_wfd_audio_codecs("lpcm_aac") == "LPCM 00000002 00, AAC 00000001 00"

    # CEA bit 8 -> 1920x1080@60p (0x00000100)
    desc = describe_video_format("00 00 02 10 00000100 00000000 00000000 00 0000 0000 00 none none")
    assert desc == "1920x1080@60p (H.264 High)"

    # CEA bit 6 -> 1280x720@60p (0x00000040)
    desc_720 = describe_video_format("00 00 01 04 00000040 00000000 00000000 00 0000 0000 00 none none")
    assert desc_720 == "1280x720@60p (H.264 Baseline)"


def test_parse_rtp_ports_and_presentation_url():
    assert parse_wfd_client_rtp_ports("RTP/AVP/UDP;unicast 19000 0 mode=play") == 19000
    assert parse_wfd_client_rtp_ports("none") is None
    assert (
        parse_wfd_presentation_url("rtsp://192.168.49.10/wfd1.0/streamid=0 none")
        == "rtsp://192.168.49.10/wfd1.0/streamid=0"
    )
