"""GStreamer 1.0 Miracast (RTP/MPEG-TS H.264 + AAC/LPCM) embedded sink pipeline."""

import threading
import time
from typing import Callable, Optional

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

Gst.init(None)


class MiracastMediaSink:
    """
    Receives MPEG-TS wrapped in RTP over UDP and renders video inside a GTK widget
    (`gtksink`) with optional audio playback and real-time stream diagnostics.
    """

    def __init__(
        self,
        latency_ms: int = 40,
        headless: bool = False,
        on_stats: Optional[Callable[[dict], None]] = None,
        on_resolution: Optional[Callable[[int, int], None]] = None,
        on_need_idr: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.latency_ms = max(0, int(latency_ms))
        self.headless = headless
        self._on_stats = on_stats
        self._on_resolution = on_resolution
        self._on_need_idr = on_need_idr
        self._on_error = on_error

        self._pipeline: Optional[Gst.Pipeline] = None
        self._video_sink: Optional[Gst.Element] = None
        self._video_flip: Optional[Gst.Element] = None
        self._audio_volume: Optional[Gst.Element] = None
        self._video_widget = None
        self._stats_timer_id: Optional[int] = None

        self._lock = threading.Lock()
        self._packets = 0
        self._bytes = 0
        self._last_stats_bytes = 0
        self._last_stats_time = time.monotonic()
        self._last_idr_req = 0.0
        self._volume = 1.0
        self._muted = False
        self._rotation_method = 0  # 0=none, 1=90r, 2=180, 3=90l
        self._video_width = 0
        self._video_height = 0
        self._running = False
        self._video_linked = False
        self._audio_linked = False

    @property
    def video_widget(self):
        return self._video_widget

    @property
    def packets_received(self) -> int:
        with self._lock:
            return self._packets

    @property
    def bytes_received(self) -> int:
        with self._lock:
            return self._bytes

    def prepare(self, rtp_port: int) -> Optional[object]:
        """
        Build and set pipeline to PLAYING on `rtp_port` before M7 PLAY is sent.
        Returns the embeddable `Gtk.Widget` when `gtksink` is available.
        """
        self.stop()

        with self._lock:
            self._packets = 0
            self._bytes = 0
            self._last_stats_bytes = 0
            self._last_stats_time = time.monotonic()
            self._video_width = 0
            self._video_height = 0
        self._video_linked = False
        self._audio_linked = False

        pipeline = Gst.Pipeline.new("pardus-miracast-sink")
        udpsrc = Gst.ElementFactory.make("udpsrc", "rtp_src")
        jitter = Gst.ElementFactory.make("rtpjitterbuffer", "jitter")
        depay = Gst.ElementFactory.make("rtpmp2tdepay", "depay")
        demux = Gst.ElementFactory.make("tsdemux", "demux")

        if not all([pipeline, udpsrc, jitter, depay, demux]):
            missing = [
                name
                for name, elem in (
                    ("udpsrc", udpsrc),
                    ("rtpjitterbuffer", jitter),
                    ("rtpmp2tdepay", depay),
                    ("tsdemux", demux),
                )
                if elem is None
            ]
            raise RuntimeError(f"Missing GStreamer elements: {', '.join(missing)}")

        udpsrc.set_property("port", int(rtp_port))
        udpsrc.set_property("buffer-size", 2097152)
        rtp_caps = Gst.Caps.from_string(
            "application/x-rtp,media=(string)video,clock-rate=(int)90000,encoding-name=(string)MP2T-ES"
        )
        udpsrc.set_property("caps", rtp_caps)

        jitter.set_property("latency", self.latency_ms)
        jitter.set_property("drop-on-latency", True)

        for elem in (udpsrc, jitter, depay, demux):
            pipeline.add(elem)

        if not (udpsrc.link(jitter) and jitter.link(depay) and depay.link(demux)):
            raise RuntimeError("Failed to link RTP/MPEG-TS input chain")

        src_pad = udpsrc.get_static_pad("src")
        if src_pad is not None:
            src_pad.add_probe(Gst.PadProbeType.BUFFER, self._on_rtp_buffer)

        demux.connect("pad-added", self._on_demux_pad_added, pipeline)

        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus_message)

        # Pre-create gtksink so caller can embed the widget right away
        self._video_widget = None
        if not self.headless:
            gtksink = Gst.ElementFactory.make("gtksink", "gtk_video_sink")
            if gtksink is not None:
                gtksink.set_property("sync", False)
                gtksink.set_property("force-aspect-ratio", True)
                self._video_sink = gtksink
                self._video_widget = gtksink.get_property("widget")
            else:
                autovideo = Gst.ElementFactory.make("autovideosink", "auto_video_sink")
                if autovideo is not None:
                    autovideo.set_property("sync", False)
                self._video_sink = autovideo
        else:
            fakesink = Gst.ElementFactory.make("fakesink", "fake_video_sink")
            if fakesink is not None:
                fakesink.set_property("sync", False)
            self._video_sink = fakesink

        self._pipeline = pipeline
        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self.stop()
            raise RuntimeError("Failed to start GStreamer sink pipeline")

        self._running = True
        if self._on_stats is not None:
            self._stats_timer_id = GLib.timeout_add(1000, self._emit_stats)

        return self._video_widget

    def set_volume(self, value: float) -> None:
        self._volume = max(0.0, min(1.5, float(value)))
        if self._audio_volume is not None:
            self._audio_volume.set_property("volume", self._volume)

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._audio_volume is not None:
            self._audio_volume.set_property("mute", self._muted)

    def rotate_cw(self) -> int:
        """Cycle video orientation 0 -> 90 -> 180 -> 270 degrees clockwise."""
        self._rotation_method = (self._rotation_method + 1) % 4
        if self._video_flip is not None:
            self._video_flip.set_property("method", self._rotation_method)
        return self._rotation_method * 90

    def reset_rotation(self) -> None:
        self._rotation_method = 0
        if self._video_flip is not None:
            self._video_flip.set_property("method", 0)

    def stop(self) -> None:
        self._running = False
        if self._stats_timer_id is not None:
            GLib.source_remove(self._stats_timer_id)
            self._stats_timer_id = None

        if self._pipeline is not None:
            bus = self._pipeline.get_bus()
            if bus is not None:
                bus.remove_signal_watch()
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None

        self._video_sink = None
        self._video_flip = None
        self._audio_volume = None
        self._video_widget = None
        self._video_linked = False
        self._audio_linked = False

    def _on_rtp_buffer(self, pad, info):
        buf = info.get_buffer()
        if buf is not None:
            size = buf.get_size()
            with self._lock:
                self._packets += 1
                self._bytes += size
        return Gst.PadProbeReturn.OK

    def _on_demux_pad_added(self, demux, pad, pipeline: Gst.Pipeline) -> None:
        caps = pad.get_current_caps() or pad.query_caps(None)
        if caps is None or caps.get_size() == 0:
            return
        media_name = caps.get_structure(0).get_name()

        if media_name.startswith("video/") and not self._video_linked:
            self._video_linked = True
            self._attach_video_branch(pad, pipeline, media_name)
        elif media_name.startswith("audio/") and not self._audio_linked:
            self._audio_linked = True
            self._attach_audio_branch(pad, pipeline)

    def _attach_video_branch(
        self, demux_pad: Gst.Pad, pipeline: Gst.Pipeline, media_name: str
    ) -> None:
        queue = Gst.ElementFactory.make("queue", "v_queue")
        decodebin = Gst.ElementFactory.make("decodebin", "v_decode")
        convert = Gst.ElementFactory.make("videoconvert", "v_convert")
        flip = Gst.ElementFactory.make("videoflip", "v_flip")
        vsink = self._video_sink

        if not all([queue, decodebin, convert, vsink]):
            return

        if flip is not None:
            flip.set_property("method", self._rotation_method)
        self._video_flip = flip

        queue.set_property("leaky", 2)  # downstream
        queue.set_property("max-size-buffers", 10)
        queue.set_property("max-size-time", 0)
        queue.set_property("max-size-bytes", 0)

        elems = [queue]
        parser = None
        if "h264" in media_name:
            parser = Gst.ElementFactory.make("h264parse", "v_h264parse")
            if parser is not None:
                elems.append(parser)
        elems.extend([decodebin, convert])
        if flip is not None:
            elems.append(flip)
        elems.append(vsink)

        for elem in elems:
            if elem.get_parent() is None:
                pipeline.add(elem)
            elem.sync_state_with_parent()

        # Link static prefix up to decodebin
        queue.link(parser) if parser else None
        (parser or queue).link(decodebin)
        if flip is not None:
            convert.link(flip)
            flip.link(vsink)
        else:
            convert.link(vsink)

        def _on_decode_pad(_db, dpad):
            dcaps = dpad.get_current_caps()
            if dcaps and dcaps.get_size() > 0:
                sname = dcaps.get_structure(0).get_name()
                if not sname.startswith("video/"):
                    return
                struct = dcaps.get_structure(0)
                ok_w, width = struct.get_int("width")
                ok_h, height = struct.get_int("height")
                if ok_w and ok_h:
                    self._video_width = width
                    self._video_height = height
                    if self._on_resolution:
                        self._on_resolution(width, height)
            sink_pad = convert.get_static_pad("sink")
            if sink_pad and not sink_pad.is_linked():
                dpad.link(sink_pad)

        decodebin.connect("pad-added", _on_decode_pad)

        v_sink_pad = vsink.get_static_pad("sink")
        if v_sink_pad is not None:
            v_sink_pad.add_probe(
                Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_video_sink_event
            )

        target_pad = queue.get_static_pad("sink")
        if target_pad and not target_pad.is_linked():
            demux_pad.link(target_pad)

    def _on_video_sink_event(self, pad, info):
        event = info.get_event()
        if event is not None and event.type == Gst.EventType.CAPS:
            caps = event.parse_caps()
            if caps and caps.get_size() > 0:
                struct = caps.get_structure(0)
                ok_w, width = struct.get_int("width")
                ok_h, height = struct.get_int("height")
                if ok_w and ok_h and (width != self._video_width or height != self._video_height):
                    self._video_width = width
                    self._video_height = height
                    if self._on_resolution:
                        self._on_resolution(width, height)
        return Gst.PadProbeReturn.OK

    def _attach_audio_branch(self, demux_pad: Gst.Pad, pipeline: Gst.Pipeline) -> None:
        if self.headless:
            sink = Gst.ElementFactory.make("fakesink", "a_fake")
            if sink is None:
                return
            sink.set_property("sync", False)
            pipeline.add(sink)
            sink.sync_state_with_parent()
            target = sink.get_static_pad("sink")
            if target:
                demux_pad.link(target)
            return

        queue = Gst.ElementFactory.make("queue", "a_queue")
        decodebin = Gst.ElementFactory.make("decodebin", "a_decode")
        convert = Gst.ElementFactory.make("audioconvert", "a_convert")
        resample = Gst.ElementFactory.make("audioresample", "a_resample")
        vol = Gst.ElementFactory.make("volume", "audio_vol")
        asink = Gst.ElementFactory.make("autoaudiosink", "a_sink")

        if not all([queue, decodebin, convert, resample, vol, asink]):
            return

        queue.set_property("leaky", 2)
        queue.set_property("max-size-time", 200 * Gst.MSECOND)
        vol.set_property("volume", self._volume)
        vol.set_property("mute", self._muted)
        asink.set_property("sync", False)
        self._audio_volume = vol

        for elem in (queue, decodebin, convert, resample, vol, asink):
            pipeline.add(elem)
            elem.sync_state_with_parent()

        queue.link(decodebin)
        convert.link(resample)
        resample.link(vol)
        vol.link(asink)

        def _on_audio_decode_pad(_db, dpad):
            dcaps = dpad.get_current_caps()
            if dcaps and dcaps.get_size() > 0:
                if not dcaps.get_structure(0).get_name().startswith("audio/"):
                    return
            sink_pad = convert.get_static_pad("sink")
            if sink_pad and not sink_pad.is_linked():
                dpad.link(sink_pad)

        decodebin.connect("pad-added", _on_audio_decode_pad)
        target_pad = queue.get_static_pad("sink")
        if target_pad and not target_pad.is_linked():
            demux_pad.link(target_pad)

    def _on_bus_message(self, bus, message) -> None:
        mtype = message.type
        if mtype == Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            if self._on_error:
                self._on_error(f"{err.message} ({debug or ''})".strip())
        elif mtype == Gst.MessageType.WARNING:
            now = time.monotonic()
            if self._on_need_idr and now - self._last_idr_req > 2.5:
                self._last_idr_req = now
                self._on_need_idr()

    def _emit_stats(self) -> bool:
        if not self._running:
            return False
        now = time.monotonic()
        with self._lock:
            total_packets = self._packets
            total_bytes = self._bytes
        dt = max(0.05, now - self._last_stats_time)
        kbps = ((total_bytes - self._last_stats_bytes) * 8.0 / 1000.0) / dt
        self._last_stats_bytes = total_bytes
        self._last_stats_time = now
        if self._on_stats:
            self._on_stats(
                {
                    "packets": total_packets,
                    "bytes": total_bytes,
                    "kbps": kbps,
                    "width": self._video_width,
                    "height": self._video_height,
                }
            )
        return True
