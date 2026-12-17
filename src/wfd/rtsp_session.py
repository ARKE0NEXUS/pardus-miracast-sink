"""Wi-Fi Display (Miracast) Reverse-RTSP client session (M1-M8, M13, M16)."""

from dataclasses import dataclass
from enum import Enum
import select
import socket
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from wfd.wfd_ie import (
    DEFAULT_WFD_CONTROL_PORT,
    build_wfd_audio_codecs,
    build_wfd_video_formats,
    describe_video_format,
    parse_wfd_client_rtp_ports,
    parse_wfd_presentation_url,
)


DEFAULT_RTP_PORT = 19000


class RtspState(str, Enum):
    IDLE = "idle"
    CONNECTING = "connecting"
    NEGOTIATING = "negotiating"
    SETUP_SENT = "setup_sent"
    PLAY_SENT = "play_sent"
    STREAMING = "streaming"
    PAUSED = "paused"
    CLOSED = "closed"
    ERROR = "error"


@dataclass(frozen=True)
class RtspMessage:
    """Parsed RTSP/1.0 request or response."""

    start_line: str
    headers: Dict[str, str]
    body: str

    @property
    def is_response(self) -> bool:
        return self.start_line.startswith("RTSP/")

    @property
    def method(self) -> str:
        if self.is_response:
            return ""
        return self.start_line.split(" ", 1)[0].strip().upper()

    @property
    def status_code(self) -> Optional[int]:
        if not self.is_response:
            return None
        parts = self.start_line.split(" ", 2)
        if len(parts) >= 2 and parts[1].isdigit():
            return int(parts[1])
        return None

    @property
    def cseq(self) -> str:
        return self.headers.get("cseq", "1")


@dataclass
class WfdSessionConfig:
    """Configuration advertised by the WFD Sink during M3/M6."""

    rtp_port: int = DEFAULT_RTP_PORT
    video_preset: str = "1080p60"
    audio_mode: str = "aac"
    connect_timeout: float = 15.0
    connect_retry_interval: float = 0.4


@dataclass
class WfdSessionInfo:
    """Negotiated session metadata exposed to the UI/media layers."""

    source_ip: str
    rtsp_port: int
    rtp_port: int
    presentation_url: str
    session_id: str
    video_format: str
    audio_codec: str
    server_port: Optional[int] = None


class RtspBufferParser:
    """Incremental RTSP/1.0 byte-stream framer supporting Content-Length."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> List[RtspMessage]:
        self._buf.extend(chunk)
        messages: List[RtspMessage] = []

        while True:
            sep_idx = self._buf.find(b"\r\n\r\n")
            sep_len = 4
            if sep_idx == -1:
                sep_idx = self._buf.find(b"\n\n")
                sep_len = 2
            if sep_idx == -1:
                break

            header_bytes = bytes(self._buf[:sep_idx])
            header_text = header_bytes.decode("utf-8", errors="replace")
            lines = [ln for ln in header_text.replace("\r\n", "\n").split("\n")]
            if not lines:
                del self._buf[: sep_idx + sep_len]
                continue

            start_line = lines[0].strip()
            headers: Dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            try:
                content_length = max(0, int(headers.get("content-length", "0")))
            except ValueError:
                content_length = 0

            body_start = sep_idx + sep_len
            total_len = body_start + content_length
            if len(self._buf) < total_len:
                break

            body_bytes = bytes(self._buf[body_start:total_len])
            del self._buf[:total_len]
            messages.append(
                RtspMessage(
                    start_line=start_line,
                    headers=headers,
                    body=body_bytes.decode("utf-8", errors="replace"),
                )
            )

        return messages


def parse_wfd_parameters(body: str) -> Dict[str, str]:
    """Parse `key: value` or bare `key` lines from an RTSP text/parameters body."""
    params: Dict[str, str] = {}
    for raw_line in body.replace("\r\n", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            params[k.strip()] = v.strip()
        else:
            params[line] = ""
    return params


def format_rtsp_response(
    cseq: str,
    status: str = "200 OK",
    headers: Optional[Dict[str, str]] = None,
    body: str = "",
) -> bytes:
    lines = [f"RTSP/1.0 {status}", f"CSeq: {cseq}"]
    if headers:
        for k, v in headers.items():
            lines.append(f"{k}: {v}")
    if body:
        body_bytes = body.encode("utf-8")
        lines.append("Content-Type: text/parameters")
        lines.append(f"Content-Length: {len(body_bytes)}")
        raw_head = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
        return raw_head + body_bytes
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")


def format_rtsp_request(
    method: str,
    uri: str,
    cseq: int,
    headers: Optional[Dict[str, str]] = None,
    body: str = "",
) -> bytes:
    lines = [f"{method} {uri} RTSP/1.0", f"CSeq: {cseq}"]
    if headers:
        for k, v in headers.items():
            lines.append(f"{k}: {v}")
    if body:
        body_bytes = body.encode("utf-8")
        lines.append("Content-Type: text/parameters")
        lines.append(f"Content-Length: {len(body_bytes)}")
        raw_head = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
        return raw_head + body_bytes
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")


class WfdRtspSession:
    """
    Runs the Miracast Reverse-RTSP handshake and keepalive loop against a WFD Source.
    """

    def __init__(
        self,
        source_ip: str,
        rtsp_port: int = DEFAULT_WFD_CONTROL_PORT,
        config: Optional[WfdSessionConfig] = None,
        on_state: Optional[Callable[[RtspState, str], None]] = None,
        on_prepare_media: Optional[Callable[[int], None]] = None,
        on_streaming: Optional[Callable[[WfdSessionInfo], None]] = None,
        on_format_changed: Optional[Callable[[str, str], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.source_ip = source_ip
        self.rtsp_port = rtsp_port
        self.config = config or WfdSessionConfig()

        self._on_state = on_state
        self._on_prepare_media = on_prepare_media
        self._on_streaming = on_streaming
        self._on_format_changed = on_format_changed
        self._on_log = on_log

        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._cmd_lock = threading.Lock()
        self._pending_idr = False

        self._state = RtspState.IDLE
        self._sink_cseq = 0
        self._pending_requests: Dict[str, str] = {}
        self._sent_m2 = False

        self._presentation_url = f"rtsp://{source_ip}/wfd1.0/streamid=0"
        self._rtp_port = self.config.rtp_port
        self._session_id = ""
        self._server_port: Optional[int] = None
        self._negotiated_video = "—"
        self._negotiated_audio = "—"

    @property
    def state(self) -> RtspState:
        return self._state

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="wfd-rtsp", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake()
        if self._thread and self._thread.is_alive() and threading.current_thread() != self._thread:
            self._thread.join(timeout=3.0)
        self._close_pipes()

    def request_idr(self) -> None:
        """Ask the WFD Source to immediately emit an H.264 IDR keyframe (M13)."""
        with self._cmd_lock:
            self._pending_idr = True
        self._wake()

    def _wake(self) -> None:
        if self._wake_w is not None:
            try:
                self._wake_w.send(b"\x01")
            except OSError:
                pass

    def _close_pipes(self) -> None:
        for sock_fd in (self._wake_r, self._wake_w):
            if sock_fd is not None:
                try:
                    sock_fd.close()
                except OSError:
                    pass
        self._wake_r = None
        self._wake_w = None

    def _log(self, msg: str) -> None:
        if self._on_log:
            self._on_log(msg)

    def _set_state(self, state: RtspState, detail: str = "") -> None:
        self._state = state
        if self._on_state:
            self._on_state(state, detail)

    def _next_cseq(self) -> int:
        self._sink_cseq += 1
        return self._sink_cseq

    def _send(self, payload: bytes) -> None:
        if self._sock is not None:
            self._sock.sendall(payload)

    def _send_request(
        self,
        method: str,
        uri: str,
        headers: Optional[Dict[str, str]] = None,
        body: str = "",
    ) -> int:
        cseq = self._next_cseq()
        self._pending_requests[str(cseq)] = method
        raw = format_rtsp_request(method, uri, cseq, headers=headers, body=body)
        self._log(f"RTSP -> {method} {uri} (CSeq={cseq})")
        self._send(raw)
        return cseq

    def _connect_with_retry(self) -> Optional[socket.socket]:
        deadline = time.monotonic() + self.config.connect_timeout
        self._set_state(RtspState.CONNECTING, f"{self.source_ip}:{self.rtsp_port}")
        last_err = ""

        while not self._stop_event.is_set():
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(3.0)
            try:
                sock.connect((self.source_ip, self.rtsp_port))
                sock.setblocking(False)
                return sock
            except OSError as exc:
                last_err = str(exc)
                sock.close()
                if time.monotonic() >= deadline:
                    self._set_state(
                        RtspState.ERROR,
                        f"RTSP connection to {self.source_ip}:{self.rtsp_port} failed: {last_err}",
                    )
                    return None
                self._stop_event.wait(self.config.connect_retry_interval)
        return None

    def _run(self) -> None:
        sock = self._connect_with_retry()
        if sock is None:
            return
        self._sock = sock
        self._set_state(RtspState.NEGOTIATING, f"{self.source_ip}:{self.rtsp_port}")
        parser = RtspBufferParser()

        try:
            while not self._stop_event.is_set():
                read_fds = [sock]
                if self._wake_r is not None:
                    read_fds.append(self._wake_r)

                readable, _, _ = select.select(read_fds, [], [], 1.0)

                if self._wake_r is not None and self._wake_r in readable:
                    try:
                        self._wake_r.recv(1024)
                    except OSError:
                        pass
                    self._flush_pending_commands()

                if self._stop_event.is_set():
                    break

                if sock in readable:
                    try:
                        chunk = sock.recv(8192)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        self._log("RTSP peer closed connection")
                        break
                    for msg in parser.feed(chunk):
                        self._handle_message(msg)
                        if self._stop_event.is_set():
                            break
        except OSError as exc:
            if not self._stop_event.is_set():
                self._set_state(RtspState.ERROR, str(exc))
        finally:
            self._send_teardown_if_active()
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None
            if self._state not in (RtspState.ERROR,):
                self._set_state(RtspState.CLOSED, "")

    def _flush_pending_commands(self) -> None:
        send_idr = False
        with self._cmd_lock:
            if self._pending_idr and self._state == RtspState.STREAMING:
                send_idr = True
            self._pending_idr = False
        if send_idr:
            self._send_request(
                "SET_PARAMETER",
                "rtsp://localhost/wfd1.0",
                body="wfd_idr_request\r\n",
            )

    def _send_teardown_if_active(self) -> None:
        if self._sock is None or not self._session_id:
            return
        try:
            self._sock.setblocking(True)
            self._sock.settimeout(0.5)
            self._send_request(
                "TEARDOWN",
                self._presentation_url,
                headers={"Session": self._session_id},
            )
            self._sock.shutdown(socket.SHUT_WR)
            # Drain briefly so kernel sends FIN instead of RST on peer 200 OK
            self._sock.settimeout(0.2)
            self._sock.recv(1024)
        except OSError:
            pass
        finally:
            self._session_id = ""

    def _handle_message(self, msg: RtspMessage) -> None:
        if msg.is_response:
            self._handle_response(msg)
            return

        method = msg.method
        self._log(f"RTSP <- {method} (CSeq={msg.cseq})")

        if method == "OPTIONS":
            self._handle_m1_options(msg)
        elif method == "GET_PARAMETER":
            self._handle_get_parameter(msg)
        elif method == "SET_PARAMETER":
            self._handle_set_parameter(msg)
        elif method == "TEARDOWN":
            self._send(format_rtsp_response(msg.cseq))
            self._stop_event.set()
        else:
            self._send(format_rtsp_response(msg.cseq, status="501 Not Implemented"))

    def _handle_m1_options(self, msg: RtspMessage) -> None:
        resp = format_rtsp_response(
            msg.cseq,
            headers={
                "Public": (
                    "org.wfa.wfd1.0, SETUP, TEARDOWN, PLAY, PAUSE, "
                    "GET_PARAMETER, SET_PARAMETER"
                )
            },
        )
        self._send(resp)
        if not self._sent_m2:
            self._sent_m2 = True
            self._send_request(
                "OPTIONS",
                "*",
                headers={"Require": "org.wfa.wfd1.0"},
            )

    def _capability_value(self, key: str) -> Optional[str]:
        table = {
            "wfd_video_formats": build_wfd_video_formats(self.config.video_preset),
            "wfd_audio_codecs": build_wfd_audio_codecs(self.config.audio_mode),
            "wfd_client_rtp_ports": (
                f"RTP/AVP/UDP;unicast {self._rtp_port} 0 mode=play"
            ),
            "wfd_3d_video_formats": "none",
            "wfd_content_protection": "none",
            "wfd_display_edid": "none",
            "wfd_coupled_sink": "none",
            "wfd_uibc_capability": "none",
            "wfd_connector_type": "05",
            "wfd_standby_resume_capability": "none",
            "wfd_idr_request_capability": "1",
        }
        return table.get(key)

    def _handle_get_parameter(self, msg: RtspMessage) -> None:
        # Empty GET_PARAMETER during active session is M16 keepalive
        requested = [
            line.strip()
            for line in msg.body.replace("\r\n", "\n").split("\n")
            if line.strip()
        ]
        if not requested:
            headers = {"Session": self._session_id} if self._session_id else None
            self._send(format_rtsp_response(msg.cseq, headers=headers))
            return

        lines: List[str] = []
        for key in requested:
            val = self._capability_value(key)
            if val is not None:
                lines.append(f"{key}: {val}")
        body = ("\r\n".join(lines) + "\r\n") if lines else ""
        self._send(format_rtsp_response(msg.cseq, body=body))

    def _handle_set_parameter(self, msg: RtspMessage) -> None:
        params = parse_wfd_parameters(msg.body)
        if "wfd_presentation_URL" in params:
            url = parse_wfd_presentation_url(params["wfd_presentation_URL"])
            if url:
                self._presentation_url = url
        if "wfd_client_rtp_ports" in params:
            port = parse_wfd_client_rtp_ports(params["wfd_client_rtp_ports"])
            if port:
                self._rtp_port = port

        format_updated = False
        if "wfd_video_formats" in params:
            self._negotiated_video = describe_video_format(params["wfd_video_formats"])
            format_updated = True
        if "wfd_audio_codecs" in params:
            self._negotiated_audio = params["wfd_audio_codecs"]
            format_updated = True

        self._send(format_rtsp_response(msg.cseq))

        if format_updated and self._state == RtspState.STREAMING and self._on_format_changed:
            self._on_format_changed(self._negotiated_video, self._negotiated_audio)

        trigger = params.get("wfd_trigger_method", "").strip().upper()
        if trigger == "SETUP":
            if self._on_prepare_media:
                self._on_prepare_media(self._rtp_port)
            self._set_state(RtspState.SETUP_SENT, f"UDP :{self._rtp_port}")
            self._send_request(
                "SETUP",
                self._presentation_url,
                headers={
                    "Transport": f"RTP/AVP/UDP;unicast;client_port={self._rtp_port}"
                },
            )
        elif trigger == "PLAY":
            if self._session_id:
                self._set_state(RtspState.PLAY_SENT, self._session_id)
                self._send_request(
                    "PLAY",
                    self._presentation_url,
                    headers={"Session": self._session_id},
                )
        elif trigger == "PAUSE":
            self._set_state(RtspState.PAUSED, "")
        elif trigger == "TEARDOWN":
            self._log("Received TEARDOWN trigger from Source")
            if self._session_id:
                self._send_request(
                    "TEARDOWN",
                    self._presentation_url,
                    headers={"Session": self._session_id},
                )
                self._session_id = ""
            self._stop_event.set()

    def _handle_response(self, msg: RtspMessage) -> None:
        orig_method = self._pending_requests.pop(msg.cseq, "")
        status = msg.status_code or 0
        self._log(f"RTSP <- {status} ({orig_method or 'unknown'}, CSeq={msg.cseq})")

        if status >= 400:
            self._set_state(RtspState.ERROR, f"{orig_method} failed with RTSP {status}")
            self._stop_event.set()
            return

        if orig_method == "SETUP":
            raw_session = msg.headers.get("session", "")
            self._session_id = raw_session.split(";", 1)[0].strip()
            transport = msg.headers.get("transport", "")
            self._server_port = _parse_server_port(transport)
            self._set_state(RtspState.PLAY_SENT, self._session_id)
            self._send_request(
                "PLAY",
                self._presentation_url,
                headers={"Session": self._session_id},
            )
        elif orig_method == "PLAY":
            self._set_state(RtspState.STREAMING, f"{self._negotiated_video}")
            if self._on_streaming:
                self._on_streaming(
                    WfdSessionInfo(
                        source_ip=self.source_ip,
                        rtsp_port=self.rtsp_port,
                        rtp_port=self._rtp_port,
                        presentation_url=self._presentation_url,
                        session_id=self._session_id,
                        video_format=self._negotiated_video,
                        audio_codec=self._negotiated_audio,
                        server_port=self._server_port,
                    )
                )


def _parse_server_port(transport: str) -> Optional[int]:
    for part in transport.split(";"):
        part = part.strip()
        if part.startswith("server_port="):
            val = part.split("=", 1)[1].split("-", 1)[0].strip()
            if val.isdigit():
                return int(val)
    return None
