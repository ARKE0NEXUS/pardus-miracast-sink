"""Wi-Fi Display (Miracast) Information Elements and RTSP parameter codecs."""

from dataclasses import dataclass
from enum import IntEnum
import re
import struct
from typing import Dict, List, Optional, Tuple


WFA_OUI = b"\x50\x6f\x9a"
WFA_WFD_OUI_TYPE = 0x0A
DEFAULT_WFD_CONTROL_PORT = 7236
DEFAULT_MAX_THROUGHPUT_MBPS = 300


class WfdDeviceType(IntEnum):
    SOURCE = 0
    PRIMARY_SINK = 1
    SECONDARY_SINK = 2
    SOURCE_PRIMARY_SINK = 3


class WfdSubelementId(IntEnum):
    DEVICE_INFO = 0
    ASSOCIATED_BSSID = 1
    COUPLED_SINK_INFO = 6
    EXTENDED_CAPABILITY = 7


# CEA resolution & refresh rate table indices (WFD Technical Spec Table 5-10)
CEA_MODES: Dict[int, Tuple[int, int, int, str]] = {
    0: (640, 480, 60, "640x480@60p"),
    1: (720, 480, 60, "720x480@60p"),
    2: (720, 480, 60, "720x480@60i"),
    3: (720, 576, 50, "720x576@50p"),
    4: (720, 576, 50, "720x576@50i"),
    5: (1280, 720, 30, "1280x720@30p"),
    6: (1280, 720, 60, "1280x720@60p"),
    7: (1920, 1080, 30, "1920x1080@30p"),
    8: (1920, 1080, 60, "1920x1080@60p"),
    9: (1920, 1080, 60, "1920x1080@60i"),
    10: (1280, 720, 25, "1280x720@25p"),
    11: (1280, 720, 50, "1280x720@50p"),
    12: (1920, 1080, 25, "1920x1080@25p"),
    13: (1920, 1080, 50, "1920x1080@50p"),
    14: (1920, 1080, 50, "1920x1080@50i"),
    15: (1280, 720, 24, "1280x720@24p"),
    16: (1920, 1080, 24, "1920x1080@24p"),
}

VESA_MODES: Dict[int, Tuple[int, int, int, str]] = {
    0: (800, 600, 30, "800x600@30p"),
    1: (800, 600, 60, "800x600@60p"),
    2: (1024, 768, 30, "1024x768@30p"),
    3: (1024, 768, 60, "1024x768@60p"),
    4: (1152, 864, 30, "1152x864@30p"),
    5: (1152, 864, 60, "1152x864@60p"),
    6: (1280, 768, 30, "1280x768@30p"),
    7: (1280, 768, 60, "1280x768@60p"),
    8: (1280, 800, 30, "1280x800@30p"),
    9: (1280, 800, 60, "1280x800@60p"),
    10: (1360, 768, 30, "1360x768@30p"),
    11: (1360, 768, 60, "1360x768@60p"),
    12: (1366, 768, 30, "1366x768@30p"),
    13: (1366, 768, 60, "1366x768@60p"),
    14: (1280, 1024, 30, "1280x1024@30p"),
    15: (1280, 1024, 60, "1280x1024@60p"),
    16: (1400, 1050, 30, "1400x1050@30p"),
    17: (1400, 1050, 60, "1400x1050@60p"),
    18: (1440, 900, 30, "1440x900@30p"),
    19: (1440, 900, 60, "1440x900@60p"),
    20: (1600, 900, 30, "1600x900@30p"),
    21: (1600, 900, 60, "1600x900@60p"),
    22: (1600, 1200, 30, "1600x1200@30p"),
    23: (1600, 1200, 60, "1600x1200@60p"),
    24: (1680, 1024, 30, "1680x1024@30p"),
    25: (1680, 1024, 60, "1680x1024@60p"),
    26: (1680, 1050, 30, "1680x1050@30p"),
    27: (1680, 1050, 60, "1680x1050@60p"),
    28: (1920, 1200, 30, "1920x1200@30p"),
}

HH_MODES: Dict[int, Tuple[int, int, int, str]] = {
    0: (800, 480, 30, "800x480@30p"),
    1: (800, 480, 60, "800x480@60p"),
    2: (854, 480, 30, "854x480@30p"),
    3: (854, 480, 60, "854x480@60p"),
    4: (864, 480, 30, "864x480@30p"),
    5: (864, 480, 60, "864x480@60p"),
    6: (640, 360, 30, "640x360@30p"),
    7: (640, 360, 60, "640x360@60p"),
    8: (960, 540, 30, "960x540@30p"),
    9: (960, 540, 60, "960x540@60p"),
    10: (848, 480, 30, "848x480@30p"),
    11: (848, 480, 60, "848x480@60p"),
}

VIDEO_PROFILE_PRESETS: Dict[str, Tuple[int, int, int, int, int]] = {
    # preset_name: (native_byte, h264_level_mask, cea_mask, vesa_mask, hh_mask)
    "1080p60": (0x40, 0x10, 0x0001FFFF, 0x3FFFFFFF, 0x00000FFF),
    "1080p30": (0x38, 0x08, 0x0001DEFF, 0x15555555, 0x00000FFF),
    "720p60": (0x30, 0x04, 0x00000C7F, 0x00003FFF, 0x00000FFF),
}


@dataclass(frozen=True)
class WfdDeviceInfo:
    """Decoded WFD Device Information subelement (ID 0)."""

    device_type: WfdDeviceType
    session_available: bool
    control_port: int
    max_throughput_mbps: int
    coupled_sink_supported: bool = False
    wsd_supported: bool = False
    preferred_connectivity: int = 0
    content_protection: bool = False

    @property
    def is_source(self) -> bool:
        return self.device_type in (
            WfdDeviceType.SOURCE,
            WfdDeviceType.SOURCE_PRIMARY_SINK,
        )

    @property
    def is_sink(self) -> bool:
        return self.device_type in (
            WfdDeviceType.PRIMARY_SINK,
            WfdDeviceType.SECONDARY_SINK,
            WfdDeviceType.SOURCE_PRIMARY_SINK,
        )


def encode_wfd_device_info_bitmap(
    device_type: WfdDeviceType = WfdDeviceType.PRIMARY_SINK,
    available: bool = True,
    coupled_sink: bool = False,
    wsd: bool = False,
    preferred_connectivity: int = 0,
    content_protection: bool = False,
) -> int:
    """Build the 16-bit WFD Device Information bitmap."""
    bitmap = int(device_type) & 0x03
    if coupled_sink:
        bitmap |= 0x01 << 2
    if available:
        bitmap |= 0x01 << 4
    if wsd:
        bitmap |= 0x01 << 6
    if preferred_connectivity & 0x01:
        bitmap |= 0x01 << 7
    if content_protection:
        bitmap |= 0x01 << 8
    return bitmap


def encode_wfd_ies(
    device_type: WfdDeviceType = WfdDeviceType.PRIMARY_SINK,
    available: bool = True,
    control_port: int = DEFAULT_WFD_CONTROL_PORT,
    max_throughput_mbps: int = DEFAULT_MAX_THROUGHPUT_MBPS,
    include_extended_cap: bool = True,
) -> bytes:
    """
    Encode WFD subelements in the format expected by wpa_supplicant D-Bus `WFDIEs`.

    wpa_supplicant wraps these TLV subelements inside the 802.11 WFA Vendor IE
    (0xdd <len> 50 6f 9a 0a ...).
    """
    bitmap = encode_wfd_device_info_bitmap(
        device_type=device_type,
        available=available,
    )
    payload = bytearray(
        struct.pack(
            "!BHHHH",
            WfdSubelementId.DEVICE_INFO,
            6,
            bitmap,
            control_port & 0xFFFF,
            max_throughput_mbps & 0xFFFF,
        )
    )
    if include_extended_cap:
        # Subelement 7: WFD Extended Capability (length 2, 0x0000 = no optional extensions)
        payload.extend(struct.pack("!BHH", WfdSubelementId.EXTENDED_CAPABILITY, 2, 0x0000))
    return bytes(payload)


def _strip_vendor_ie_wrapper(raw: bytes) -> bytes:
    """Accept both raw WFD subelements and wrapped 802.11 Vendor Specific IEs."""
    if len(raw) >= 6 and raw[0] == 0xDD and raw[2:5] == WFA_OUI and raw[5] == WFA_WFD_OUI_TYPE:
        ie_len = raw[1]
        end = min(len(raw), 2 + ie_len)
        return raw[6:end]
    return raw


def decode_wfd_ies(raw: bytes) -> Optional[WfdDeviceInfo]:
    """Decode WFD Device Information from wpa_supplicant `WFDIEs` bytes."""
    if not raw:
        return None

    data = _strip_vendor_ie_wrapper(raw)
    offset = 0
    while offset + 3 <= len(data):
        sub_id = data[offset]
        sub_len = struct.unpack_from("!H", data, offset + 1)[0]
        offset += 3
        if offset + sub_len > len(data):
            break
        body = data[offset : offset + sub_len]
        offset += sub_len

        if sub_id == WfdSubelementId.DEVICE_INFO and len(body) >= 6:
            bitmap, port, throughput = struct.unpack_from("!HHH", body, 0)
            return WfdDeviceInfo(
                device_type=WfdDeviceType(bitmap & 0x03),
                coupled_sink_supported=bool((bitmap >> 2) & 0x03),
                session_available=((bitmap >> 4) & 0x03) == 0x01,
                wsd_supported=bool((bitmap >> 6) & 0x01),
                preferred_connectivity=(bitmap >> 7) & 0x01,
                content_protection=bool((bitmap >> 8) & 0x01),
                control_port=port if port > 0 else DEFAULT_WFD_CONTROL_PORT,
                max_throughput_mbps=throughput,
            )

    return None


def build_wfd_video_formats(preset: str = "1080p60") -> str:
    """
    Build `wfd_video_formats` string advertising both H.264 High (02) and
    Constrained Baseline (01) profiles for broad Android/Windows compatibility.
    """
    native, level, cea, vesa, hh = VIDEO_PROFILE_PRESETS.get(
        preset, VIDEO_PROFILE_PRESETS["1080p60"]
    )
    chp_entry = (
        f"02 {level:02X} {cea:08X} {vesa:08X} {hh:08X} "
        "00 0000 0000 00 none none"
    )
    cbp_entry = (
        f"01 {level:02X} {cea:08X} {vesa:08X} {hh:08X} "
        "00 0000 0000 00 none none"
    )
    return f"{native:02X} 00 {chp_entry}, {cbp_entry}"


def build_wfd_audio_codecs(mode: str = "aac") -> str:
    """Build `wfd_audio_codecs` value."""
    if mode == "lpcm_aac":
        return "LPCM 00000002 00, AAC 00000001 00"
    if mode == "lpcm":
        return "LPCM 00000002 00"
    return "AAC 00000001 00"


def _lowest_set_bit(mask: int) -> Optional[int]:
    if mask <= 0:
        return None
    return (mask & -mask).bit_length() - 1


def describe_video_format(value: str) -> str:
    """Convert an M4 selected `wfd_video_formats` string to a human label."""
    stripped = value.strip()
    if not stripped or stripped.lower() == "none":
        return "—"
    first_codec = stripped.split(",", 1)[0].strip()
    parts = first_codec.split()
    # Format: <native> <preferred> <profile> <level> <cea> <vesa> <hh> ...
    if len(parts) < 7:
        return stripped
    try:
        profile_val = int(parts[2], 16)
        cea_mask = int(parts[4], 16)
        vesa_mask = int(parts[5], 16)
        hh_mask = int(parts[6], 16)
    except ValueError:
        return stripped

    profile_name = "H.264 High" if (profile_val & 0x02) else "H.264 Baseline"

    for mask, table in ((cea_mask, CEA_MODES), (vesa_mask, VESA_MODES), (hh_mask, HH_MODES)):
        bit = _lowest_set_bit(mask)
        if bit is not None and bit in table:
            return f"{table[bit][3]} ({profile_name})"

    if len(parts) >= 13 and parts[11].lower() != "none" and parts[12].lower() != "none":
        try:
            w = int(parts[11], 16)
            h = int(parts[12], 16)
            return f"{w}x{h} ({profile_name})"
        except ValueError:
            pass

    return profile_name


def parse_wfd_client_rtp_ports(value: str) -> Optional[int]:
    """Parse primary UDP RTP port from `wfd_client_rtp_ports` parameter."""
    match = re.search(r"RTP/AVP/UDP;unicast\s+(\d+)", value)
    if match:
        return int(match.group(1))
    return None


def parse_wfd_presentation_url(value: str) -> Optional[str]:
    """Parse primary `rtsp://...` URL from `wfd_presentation_URL`."""
    for token in value.strip().split():
        if token.startswith("rtsp://"):
            return token
    return None
