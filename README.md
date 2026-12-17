# Pardus Miracast Receiver (WFD-Sink)

NetworkManager-compatible **Wi-Fi Display (Miracast WFD-Sink)** receiver application for Pardus Linux (GNOME, Xfce, and ETAP).

## Architecture
- **NetworkManager coexistence (`src/p2p/nm_coexistence.py`, `src/p2p/wfd_p2p_daemon.py`):** The helper uses the system `wpa_supplicant` D-Bus API (`fi.w1.wpa_supplicant1`) and temporarily marks only `p2p-dev-*` and ephemeral `p2p-*` group interfaces unmanaged while regular Wi-Fi stays online. The GTK window talks to it on `/run/pardus-miracast-sink/control.sock` and opens the RTSP stream itself.
- **WFD IE & Reverse-RTSP Engine (`src/wfd/wfd_ie.py`, `src/wfd/rtsp_session.py`):** Encodes/decodes WFD Information Elements and runs the full M1–M8, M13 (`wfd_idr_request`), and M16 keepalive state machine over unprivileged TCP.
- **Embedded GStreamer Sink (`src/media/gstreamer_sink.py`):** Receives MPEG-TS over RTP/UDP and embeds H.264 video + AAC/LPCM audio inside the GTK 3 window via `gtksink`.

## Tests & Debian Packaging
```bash
pytest
dpkg-buildpackage -us -uc -b
```
