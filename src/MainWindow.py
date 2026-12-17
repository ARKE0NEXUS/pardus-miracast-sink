"""Main GTK 3 window for Pardus Miracast Receiver (WFD-Sink)."""

from collections import deque
import locale
from pathlib import Path
import socket
import time
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk

from media.gstreamer_sink import MiracastMediaSink
from p2p.nm_coexistence import WifiInterfaceInfo
from p2p.p2p_controller import P2pController
from wfd.rtsp_session import (
    DEFAULT_RTP_PORT,
    RtspState,
    WfdRtspSession,
    WfdSessionConfig,
    WfdSessionInfo,
)
from wfd.trusted_devices import TrustedDeviceStore
from wfd.wfd_ie import DEFAULT_WFD_CONTROL_PORT


_ROOT_DIR = Path(__file__).resolve().parent.parent
_LOCALEDIR = _ROOT_DIR / "locale"
if not _LOCALEDIR.is_dir():
    _PO_DIR = _ROOT_DIR / "po"
    _LOCALEDIR = _PO_DIR if (_PO_DIR / "tr" / "LC_MESSAGES").is_dir() else Path("/usr/share/locale")

locale.bindtextdomain("pardus-miracast-sink", str(_LOCALEDIR))
locale.textdomain("pardus-miracast-sink")
_ = locale.gettext


class MainWindow:
    """Orchestrates UI, Wi-Fi P2P daemon, RTSP session, and GStreamer sink."""

    def __init__(self, application: Gtk.Application, autostart: bool = False) -> None:
        self.application = application
        self.builder = Gtk.Builder()
        self.builder.set_translation_domain("pardus-miracast-sink")
        self.builder.add_from_file(str(_ROOT_DIR / "ui" / "MainWindow.glade"))

        self._logs: deque[str] = deque(maxlen=400)
        self._interfaces: list[WifiInterfaceInfo] = []
        self._receiver_active = False
        self._is_fullscreen = False
        self._inhibit_cookie = 0
        self._hud_timer_id: Optional[int] = None

        self.trusted_devices = TrustedDeviceStore()
        self.p2p = P2pController(
            on_event=lambda ev: GLib.idle_add(self._on_p2p_event, ev),
            on_exit=lambda rc: GLib.idle_add(self._on_p2p_exit, rc),
        )
        self.rtsp: Optional[WfdRtspSession] = None
        self.media: Optional[MiracastMediaSink] = None
        self._log_buffer: Optional[Gtk.TextBuffer] = None
        self._log_dialog: Optional[Gtk.Dialog] = None
        self._active_video_widget = None
        self._current_peer_name = ""
        self._current_source_ip = ""

        self._bind_glade_widgets()
        self._build_setup_page()
        self._connect_signals()
        self._refresh_interfaces()

        self.window.set_application(application)
        self.window.show_all()
        self.pin_banner.hide()

        if autostart and any(i.p2p_supported for i in self._interfaces):
            GLib.idle_add(lambda: self._start_p2p_receiver() or False)

    def _bind_glade_widgets(self) -> None:
        self.window: Gtk.ApplicationWindow = self.builder.get_object("main_window")
        self.window.set_position(Gtk.WindowPosition.CENTER)
        self.header_bar: Gtk.HeaderBar = self.builder.get_object("header_bar")
        self.toggle_button: Gtk.Button = self.builder.get_object("toggle_button")
        self.fullscreen_button: Gtk.Button = self.builder.get_object("fullscreen_button")
        self.volume_scale: Gtk.Scale = self.builder.get_object("volume_scale")
        self.mute_check: Gtk.CheckButton = self.builder.get_object("mute_check")
        self.main_stack: Gtk.Stack = self.builder.get_object("main_stack")
        self.setup_root: Gtk.Box = self.builder.get_object("setup_root")
        self.video_event_box: Gtk.EventBox = self.builder.get_object("video_event_box")
        self.video_container: Gtk.Box = self.builder.get_object("video_container")
        self.player_bar: Gtk.Box = self.builder.get_object("player_bar")
        self.stream_info_label: Gtk.Label = self.builder.get_object("stream_info_label")
        self.rotate_button: Gtk.Button = self.builder.get_object("rotate_button")
        self.idr_button: Gtk.Button = self.builder.get_object("idr_button")
        self.disconnect_button: Gtk.Button = self.builder.get_object("disconnect_button")

        self.touch_hud_revealer: Gtk.Revealer = self.builder.get_object("touch_hud_revealer")
        self.hud_exit_fs_button: Gtk.Button = self.builder.get_object("hud_exit_fs_button")
        self.hud_rotate_button: Gtk.Button = self.builder.get_object("hud_rotate_button")
        self.hud_idr_button: Gtk.Button = self.builder.get_object("hud_idr_button")
        self.hud_mute_button: Gtk.Button = self.builder.get_object("hud_mute_button")
        self.hud_disconnect_button: Gtk.Button = self.builder.get_object("hud_disconnect_button")

        self.menu_trusted_button = self.builder.get_object("menu_trusted_button")
        self.menu_direct_button = self.builder.get_object("menu_direct_button")
        self.menu_logs_button = self.builder.get_object("menu_logs_button")
        self.menu_about_button = self.builder.get_object("menu_about_button")
        self.menu_popover: Gtk.Popover = self.builder.get_object("menu_popover")
        self.about_dialog: Gtk.AboutDialog = self.builder.get_object("about_dialog")
        self.about_dialog.set_transient_for(self.window)

        self.volume_scale.set_range(0.0, 100.0)
        self.volume_scale.set_value(100.0)
        self.volume_scale.set_increments(5.0, 10.0)

        self.video_event_box.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.TOUCH_MASK
        )

        version_file = _ROOT_DIR / "src" / "__version__"
        if version_file.is_file():
            self.about_dialog.set_version(version_file.read_text(encoding="utf-8").strip())

    def _build_setup_page(self) -> None:
        hero_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        self.status_icon = Gtk.Image.new_from_icon_name(
            "video-display-symbolic", Gtk.IconSize.DIALOG
        )
        self.status_icon.set_pixel_size(48)

        title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        title_col.set_hexpand(True)
        self.status_title = Gtk.Label(xalign=0)
        self.status_title.set_markup(
            f"<span size='large' weight='bold'>{GLib.markup_escape_text(_('Ready to Receive Screen Mirroring'), -1)}</span>"
        )
        self.status_desc = Gtk.Label(xalign=0, wrap=True)
        self.status_desc.set_text(
            _(
                "Your regular Wi-Fi connection remains managed by NetworkManager. "
                "Start the receiver, then open Cast / Smart View on your Android phone or Win+K on Windows."
            )
        )
        title_col.pack_start(self.status_title, False, False, 0)
        title_col.pack_start(self.status_desc, False, False, 0)

        self.status_badge = Gtk.Label(label=_("Idle"))
        self.status_badge.set_valign(Gtk.Align.START)

        top_row.pack_start(self.status_icon, False, False, 0)
        top_row.pack_start(title_col, True, True, 0)
        top_row.pack_start(self.status_badge, False, False, 0)
        hero_box.pack_start(top_row, False, False, 0)

        steps_label = Gtk.Label(xalign=0, wrap=True)
        steps_label.set_text(
            _(
                "1. Click 'Start Receiver' above   ·   "
                "2. Open 'Cast / Wireless Display' on Android   ·   "
                "3. Select your Pardus screen name"
            )
        )
        hero_box.pack_start(steps_label, False, False, 0)

        self.pin_banner = Gtk.InfoBar()
        self.pin_banner.set_message_type(Gtk.MessageType.INFO)
        self.pin_banner.set_show_close_button(False)
        self._pin_label = Gtk.Label(xalign=0)
        self.pin_banner.get_content_area().add(self._pin_label)
        hero_box.pack_start(self.pin_banner, False, False, 0)

        self.setup_root.pack_start(self._frame(hero_box), False, False, 0)

        # 2. Adapter, Identity & Classroom Security Card
        net_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)

        net_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        net_title = Gtk.Label(xalign=0)
        net_title.set_markup(
            f"<b>{GLib.markup_escape_text(_('Wi-Fi Direct & Classroom Settings'), -1)}</b>"
        )
        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        refresh_btn.set_tooltip_text(_("Rescan Wi-Fi Adapters"))
        refresh_btn.connect("clicked", lambda _b: self._refresh_interfaces())
        net_header.pack_start(net_title, True, True, 0)
        net_header.pack_start(refresh_btn, False, False, 0)
        net_card.pack_start(net_header, False, False, 0)

        grid = Gtk.Grid(column_spacing=14, row_spacing=10)

        # Interface combo
        grid.attach(Gtk.Label(label=_("Wi-Fi Adapter:"), xalign=0), 0, 0, 1, 1)
        self.iface_combo = Gtk.ComboBoxText()
        self.iface_combo.set_hexpand(True)
        self.iface_combo.connect("changed", lambda _c: self._update_adapter_hint())
        grid.attach(self.iface_combo, 1, 0, 1, 1)

        self.adapter_hint_label = Gtk.Label(xalign=0, wrap=True)
        self.adapter_hint_label.get_style_context().add_class("dim-label")
        grid.attach(self.adapter_hint_label, 1, 1, 1, 1)

        # Screen name
        grid.attach(Gtk.Label(label=_("Display Name:"), xalign=0), 0, 2, 1, 1)
        self.device_name_entry = Gtk.Entry()
        default_host = socket.gethostname().split(".", 1)[0]
        self.device_name_entry.set_text(f"Pardus Tahta ({default_host})"[:32])
        self.device_name_entry.set_max_length(32)
        grid.attach(self.device_name_entry, 1, 2, 1, 1)

        # Classroom / ETAP connection approval policy
        grid.attach(Gtk.Label(label=_("Connection Security:"), xalign=0), 0, 3, 1, 1)
        self.policy_combo = Gtk.ComboBoxText()
        self.policy_combo.append("ask_or_trusted", _("Ask Confirmation / Auto for Trusted (ETAP Recommended)"))
        self.policy_combo.append("trusted_only", _("Allow Trusted Devices Only"))
        self.policy_combo.append("auto_all", _("Auto-Accept All Devices"))
        self.policy_combo.set_active_id("ask_or_trusted")
        grid.attach(self.policy_combo, 1, 3, 1, 1)

        self.auto_fullscreen_switch = Gtk.Switch(active=True, halign=Gtk.Align.START)
        grid.attach(Gtk.Label(label=_("Auto-Fullscreen When Casting Starts:"), xalign=0), 0, 4, 1, 1)
        grid.attach(self.auto_fullscreen_switch, 1, 4, 1, 1)

        net_card.pack_start(grid, False, False, 0)
        self.setup_root.pack_start(self._frame(net_card), False, False, 0)

        # 3. Advanced Settings Expander
        expander = Gtk.Expander(label=_("Advanced WFD & Media Settings"))
        adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        adv_grid = Gtk.Grid(column_spacing=14, row_spacing=10)

        adv_grid.attach(Gtk.Label(label=_("Resolution Profile:"), xalign=0), 0, 0, 1, 1)
        self.preset_combo = Gtk.ComboBoxText()
        self.preset_combo.append("1080p60", _("1920x1080 @ 60 FPS (Recommended)"))
        self.preset_combo.append("1080p30", _("1920x1080 @ 30 FPS"))
        self.preset_combo.append("720p60", _("1280x720 @ 60 FPS (Low Power)"))
        self.preset_combo.set_active_id("1080p60")
        self.preset_combo.set_hexpand(True)
        adv_grid.attach(self.preset_combo, 1, 0, 1, 1)

        adv_grid.attach(Gtk.Label(label=_("Audio Codec:"), xalign=0), 0, 1, 1, 1)
        self.audio_combo = Gtk.ComboBoxText()
        self.audio_combo.append("aac", _("AAC 48 kHz (Recommended)"))
        self.audio_combo.append("lpcm_aac", _("LPCM + AAC"))
        self.audio_combo.set_active_id("aac")
        adv_grid.attach(self.audio_combo, 1, 1, 1, 1)

        adv_grid.attach(Gtk.Label(label=_("Jitter Buffer (ms):"), xalign=0), 0, 2, 1, 1)
        self.latency_spin = Gtk.SpinButton.new_with_range(0, 250, 10)
        self.latency_spin.set_value(40)
        adv_grid.attach(self.latency_spin, 1, 2, 1, 1)

        adv_grid.attach(Gtk.Label(label=_("Local RTP UDP Port:"), xalign=0), 0, 3, 1, 1)
        self.rtp_port_spin = Gtk.SpinButton.new_with_range(1024, 65000, 1)
        self.rtp_port_spin.set_value(DEFAULT_RTP_PORT)
        adv_grid.attach(self.rtp_port_spin, 1, 3, 1, 1)

        self.autonomous_go_switch = Gtk.Switch(active=False, halign=Gtk.Align.START)
        adv_grid.attach(Gtk.Label(label=_("Autonomous Group Owner Mode:"), xalign=0), 0, 4, 1, 1)
        adv_grid.attach(self.autonomous_go_switch, 1, 4, 1, 1)

        adv_box.pack_start(adv_grid, False, False, 0)
        expander.add(self._frame(adv_box))
        self.setup_root.pack_start(expander, False, False, 0)

    def _frame(self, box: Gtk.Box) -> Gtk.Frame:
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        frame = Gtk.Frame()
        frame.set_shadow_type(Gtk.ShadowType.ETCHED_IN)
        frame.add(box)
        return frame

    def _connect_signals(self) -> None:
        self.window.connect("delete-event", self._on_delete_event)
        self.window.connect("key-press-event", self._on_key_press)
        self.video_event_box.connect("button-press-event", self._on_video_button_press)
        self.video_event_box.connect("motion-notify-event", self._on_video_motion)
        self.video_event_box.connect("touch-event", self._on_video_touch)

        self.toggle_button.connect("clicked", self._on_toggle_clicked)
        self.fullscreen_button.connect("clicked", lambda _b: self.toggle_fullscreen())
        self.rotate_button.connect("clicked", self._on_rotate_clicked)
        self.idr_button.connect("clicked", self._on_idr_clicked)
        self.disconnect_button.connect("clicked", lambda _b: self._stop_all())

        self.hud_exit_fs_button.connect("clicked", lambda _b: self._set_fullscreen(False))
        self.hud_rotate_button.connect("clicked", self._on_rotate_clicked)
        self.hud_idr_button.connect("clicked", self._on_idr_clicked)
        self.hud_mute_button.connect("clicked", self._on_hud_mute_clicked)
        self.hud_disconnect_button.connect("clicked", lambda _b: self._stop_all())

        self.volume_scale.connect("value-changed", self._on_volume_changed)
        self.mute_check.connect("toggled", self._on_mute_toggled)

        self.menu_trusted_button.connect("clicked", self._on_trusted_devices_clicked)
        self.menu_direct_button.connect("clicked", self._on_direct_connect_clicked)
        self.menu_logs_button.connect("clicked", self._on_logs_clicked)
        self.menu_about_button.connect("clicked", self._on_about_clicked)

    # ------------------------------------------------------------------ #
    # Interface discovery & receiver lifecycle
    # ------------------------------------------------------------------ #

    def _refresh_interfaces(self) -> None:
        self._interfaces = self.p2p.list_interfaces()
        self.iface_combo.remove_all()
        for info in self._interfaces:
            tag = _("P2P Ready") if info.p2p_supported else _("No P2P")
            self.iface_combo.append(info.ifname, f"{info.ifname} ({info.phy} · {tag})")
        if self._interfaces:
            preferred = next(
                (i.ifname for i in self._interfaces if i.p2p_supported),
                self._interfaces[0].ifname,
            )
            self.iface_combo.set_active_id(preferred)
        else:
            self.iface_combo.append("", _("No Wi-Fi adapter detected"))
            self.iface_combo.set_active(0)
        self._update_adapter_hint()

    def _update_adapter_hint(self) -> None:
        selected = self.iface_combo.get_active_id()
        info = next((i for i in self._interfaces if i.ifname == selected), None)
        if info is None:
            self.adapter_hint_label.set_text(
                _("No Wi-Fi Direct hardware detected. You can still use 'Direct Connect' from the menu.")
            )
            return
        parts = []
        if info.p2p_supported:
            parts.append(_("Wi-Fi Direct (P2P-GO/Client) supported"))
        else:
            parts.append(_("Driver does not advertise P2P support"))
        if info.mcc_supported:
            parts.append(_("Multi-channel concurrency supported"))
        elif info.active_freq_mhz:
            parts.append(
                _("Single-channel radio: P2P will share channel {} MHz with Wi-Fi").format(
                    info.active_freq_mhz
                )
            )
        self.adapter_hint_label.set_text(" · ".join(parts))

    def _on_toggle_clicked(self, _button) -> None:
        if self._receiver_active:
            self._stop_all()
        else:
            self._start_p2p_receiver()

    def _start_p2p_receiver(self) -> None:
        iface = self.iface_combo.get_active_id()
        if not iface:
            self._show_error(
                _("No Wi-Fi Adapter"),
                _("No Wi-Fi Direct adapter was found. Use 'Direct Connect (LAN / Test)' to test over IP."),
            )
            return

        display_name = self.device_name_entry.get_text().strip() or "Pardus Tahta"
        policy = self.policy_combo.get_active_id() or "ask_or_trusted"
        auto_accept_daemon = policy == "auto_all"

        self._receiver_active = True
        self._set_toggle_active(True)
        self.pin_banner.hide()
        self._set_status(
            _("Starting Receiver..."),
            _("Connecting to the Wi-Fi Direct helper. NetworkManager stays in charge of normal Wi-Fi."),
            badge=_("Starting"),
        )
        self._append_log(f"Starting WFD Sink on {iface} as '{display_name}' (policy={policy})")

        self.p2p.start(
            iface=iface,
            device_name=display_name,
            go_intent=14,
            wps_mode="pbc",
            auto_accept=auto_accept_daemon,
            autonomous_go=self.autonomous_go_switch.get_active(),
        )

    def _stop_all(self) -> None:
        self._receiver_active = False
        self._stop_media_and_rtsp()
        self.p2p.stop()
        self.pin_banner.hide()
        self._set_toggle_active(False)
        self._set_fullscreen(False)
        self.fullscreen_button.set_sensitive(False)
        self.main_stack.set_visible_child_name("setup")
        self.header_bar.set_subtitle(_("WFD-Sink · NetworkManager Compatible"))
        self._set_status(
            _("Ready to Receive Screen Mirroring"),
            _(
                "Your regular Wi-Fi connection remains managed by NetworkManager. "
                "Start the receiver, then open Cast / Smart View on your Android phone or Win+K on Windows."
            ),
            badge=_("Idle"),
        )

    def _stop_media_and_rtsp(self) -> None:
        self._cancel_hud_timer()
        if self.rtsp is not None:
            self.rtsp.stop()
            self.rtsp = None
        if self.media is not None:
            self.media.stop()
            self.media = None
        if self._active_video_widget is not None:
            parent = self._active_video_widget.get_parent()
            if parent is not None:
                parent.remove(self._active_video_widget)
            self._active_video_widget = None
        self._uninhibit_screen()

    def _set_toggle_active(self, active: bool) -> None:
        ctx = self.toggle_button.get_style_context()
        if active:
            self.toggle_button.set_label(_("Stop Receiver"))
            ctx.remove_class("suggested-action")
            ctx.add_class("destructive-action")
        else:
            self.toggle_button.set_label(_("Start Receiver"))
            ctx.remove_class("destructive-action")
            ctx.add_class("suggested-action")

    def _set_status(self, title: str, desc: str, badge: str) -> None:
        self.status_title.set_markup(
            f"<span size='large' weight='bold'>{GLib.markup_escape_text(title, -1)}</span>"
        )
        self.status_desc.set_text(desc)
        self.status_badge.set_text(badge)

    # ------------------------------------------------------------------ #
    # P2P Daemon events (invoked via GLib.idle_add)
    # ------------------------------------------------------------------ #

    def _on_p2p_event(self, ev: dict) -> bool:
        kind = ev.get("event")
        if kind == "log":
            self._append_log(ev.get("message", ""))
        elif kind == "ready":
            self._append_log(f"P2P interface ready: {ev.get('p2p_iface', '')}")
        elif kind == "listening":
            name = ev.get("device_name", "")
            self.pin_banner.hide()
            self.header_bar.set_subtitle(_("Discoverable as '{}'").format(name))
            self._set_status(
                _("Discoverable: {}").format(name),
                _(
                    "Waiting for an Android or Windows device to connect via Cast / Wireless Display."
                ),
                badge=_("Listening"),
            )
        elif kind == "wps_pin":
            pin = ev.get("pin", "")
            if pin:
                self._pin_label.set_text(_("WPS PIN Code: {}").format(pin))
                self.pin_banner.show()
        elif kind == "peer_request":
            self._handle_peer_request(ev)
        elif kind == "group_started":
            self.pin_banner.hide()
            role = ev.get("role", "")
            giface = ev.get("group_iface", "")
            self._append_log(f"P2P group started on {giface} (role={role})")
            self._set_status(
                _("Wi-Fi Direct Link Established"),
                _("Negotiating IP address with sender device..."),
                badge=_("Connecting"),
            )
        elif kind == "peer_ready":
            source_ip = ev.get("source_ip", "")
            rtsp_port = int(ev.get("rtsp_port", DEFAULT_WFD_CONTROL_PORT))
            peer_name = ev.get("peer_name", "Miracast")
            self._append_log(f"Peer IP ready: {peer_name} -> {source_ip}:{rtsp_port}")
            self.open_rtsp(source_ip, rtsp_port, peer_name)
        elif kind == "group_finished":
            self._append_log("P2P group finished; returning to listen state.")
            self._stop_media_and_rtsp()
            self._set_fullscreen(False)
            self.fullscreen_button.set_sensitive(False)
            self.main_stack.set_visible_child_name("setup")
            if self._receiver_active:
                name = self.device_name_entry.get_text().strip() or "Pardus Tahta"
                self._set_status(
                    _("Discoverable: {}").format(name),
                    _(
                        "Waiting for an Android or Windows device to connect via Cast / Wireless Display."
                    ),
                    badge=_("Listening"),
                )
        elif kind == "error":
            msg = self._p2p_error_text(ev)
            self._append_log(f"ERROR: {msg}")
            self._show_error(_("Miracast Error"), msg)
            if ev.get("code") in {"service_down", "forbidden", "busy"}:
                self._stop_all()
        return False

    def _p2p_error_text(self, ev: dict) -> str:
        code = ev.get("code")
        if code == "service_down":
            return _(
                "The Wi-Fi Direct helper is not running. Start it with "
                "'sudo systemctl start pardus-miracast-sink', or from a source checkout with "
                "'sudo python3 src/p2p/wfd_p2p_daemon.py'."
            )
        if code == "busy":
            return _("Another controller is already connected to the helper.")
        if code == "forbidden":
            return _("This user is not allowed to control the Miracast helper.")
        return ev.get("message") or _("Unknown P2P error")

    def _on_p2p_exit(self, rc: int) -> bool:
        if self._receiver_active:
            self._append_log(f"P2P helper connection closed (code={rc})")
            self._show_error(
                _("Miracast Helper Stopped"),
                _("The connection to the Wi-Fi Direct helper was closed."),
            )
            self._stop_all()
        return False

    def _handle_peer_request(self, ev: dict) -> None:
        name = ev.get("name", _("Unknown Device"))
        mac = ev.get("mac", "")
        method = ev.get("wps_method", "pbc")
        pin = ev.get("pin", "")
        policy = self.policy_combo.get_active_id() or "ask_or_trusted"

        if self.trusted_devices.is_trusted(mac):
            self._append_log(f"Auto-accepted trusted device: {name} ({mac})")
            self.p2p.accept_peer(ev["peer_path"], wps_method=method, pin=pin)
            return

        if policy == "trusted_only":
            self._append_log(f"Rejected untrusted device (Trusted Only policy): {name} ({mac})")
            self.p2p.reject_peer(ev["peer_path"])
            return

        if policy == "auto_all":
            self.p2p.accept_peer(ev["peer_path"], wps_method=method, pin=pin)
            return

        dialog = Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=_("Incoming Miracast Connection"),
        )
        dialog.format_secondary_text(
            _("'{}' ({}) wants to mirror its screen via {}.").format(name, mac or "P2P", method.upper())
        )
        trust_check = Gtk.CheckButton(label=_("Remember as trusted device (skip prompt next time)"))
        trust_check.set_margin_start(16)
        trust_check.set_margin_end(16)
        trust_check.set_active(bool(mac))
        trust_check.set_sensitive(bool(mac))
        dialog.get_content_area().add(trust_check)
        trust_check.show()

        resp = dialog.run()
        remember = trust_check.get_active()
        dialog.destroy()

        if resp == Gtk.ResponseType.YES:
            if remember and mac:
                self.trusted_devices.add(mac, name)
            self.p2p.accept_peer(ev["peer_path"], wps_method=method, pin=pin)
        else:
            self.p2p.reject_peer(ev["peer_path"])

    # ------------------------------------------------------------------ #
    # RTSP & GStreamer Media Session
    # ------------------------------------------------------------------ #

    def open_rtsp(self, source_ip: str, rtsp_port: int, peer_name: str) -> None:
        """Open the RTSP session and show the incoming picture in this window."""
        self._start_rtsp_and_media(source_ip, rtsp_port, peer_name)

    def _start_rtsp_and_media(self, source_ip: str, rtsp_port: int, peer_name: str) -> None:
        self._stop_media_and_rtsp()
        self._current_peer_name = peer_name
        self._current_source_ip = source_ip

        self.media = MiracastMediaSink(
            latency_ms=int(self.latency_spin.get_value()),
            on_stats=lambda st: GLib.idle_add(self._on_media_stats, st),
            on_resolution=lambda w, h: GLib.idle_add(self._on_video_resolution, w, h),
            on_need_idr=lambda: GLib.idle_add(self._on_need_idr),
            on_error=lambda err: GLib.idle_add(self._append_log, f"GStreamer error: {err}"),
        )
        self.media.set_volume(self.volume_scale.get_value() / 100.0)
        self.media.set_muted(self.mute_check.get_active())

        cfg = WfdSessionConfig(
            rtp_port=int(self.rtp_port_spin.get_value()),
            video_preset=self.preset_combo.get_active_id() or "1080p60",
            audio_mode=self.audio_combo.get_active_id() or "aac",
        )

        self.rtsp = WfdRtspSession(
            source_ip=source_ip,
            rtsp_port=rtsp_port,
            config=cfg,
            on_state=lambda st, detail: GLib.idle_add(self._on_rtsp_state, st, detail),
            on_prepare_media=self._prepare_media_sync,
            on_streaming=lambda info: GLib.idle_add(self._on_streaming_started, info),
            on_format_changed=lambda v, a: GLib.idle_add(
                self._append_log, f"Format updated: {v} | {a}"
            ),
            on_log=lambda msg: GLib.idle_add(self._append_log, msg),
        )
        self.rtsp.start()

    def _prepare_media_sync(self, rtp_port: int) -> None:
        done = []
        errors = []

        def _setup():
            try:
                if self.media is not None:
                    widget = self.media.prepare(rtp_port)
                    if widget is not None:
                        widget.add_events(
                            Gdk.EventMask.BUTTON_PRESS_MASK
                            | Gdk.EventMask.POINTER_MOTION_MASK
                            | Gdk.EventMask.TOUCH_MASK
                        )
                        widget.connect("button-press-event", self._on_video_button_press)
                        widget.connect("motion-notify-event", self._on_video_motion)
                        widget.connect("touch-event", self._on_video_touch)
                        self._active_video_widget = widget
                        self.video_container.pack_start(widget, True, True, 0)
                        widget.show()
            except Exception as exc:
                errors.append(exc)
            finally:
                done.append(True)
            return False

        GLib.idle_add(_setup)
        deadline = time.monotonic() + 2.0
        while not done and time.monotonic() < deadline:
            time.sleep(0.01)
        if errors:
            raise errors[0]

    def _on_rtsp_state(self, state: RtspState, detail: str) -> bool:
        self._append_log(f"RTSP state -> {state.value} {detail}".strip())
        if state == RtspState.CONNECTING:
            self._set_status(
                _("Connecting to {}...").format(self._current_peer_name),
                f"RTSP {detail}",
                badge=_("RTSP"),
            )
        elif state in (RtspState.ERROR, RtspState.CLOSED):
            if state == RtspState.ERROR and detail:
                self._show_error(_("RTSP Session Error"), detail)
            self._stop_media_and_rtsp()
            self._set_fullscreen(False)
            self.fullscreen_button.set_sensitive(False)
            self.main_stack.set_visible_child_name("setup")
            if self._receiver_active:
                self.p2p.set_session_busy(False)
                name = self.device_name_entry.get_text().strip() or "Pardus Tahta"
                self._set_status(
                    _("Discoverable: {}").format(name),
                    _(
                        "Waiting for an Android or Windows device to connect via Cast / Wireless Display."
                    ),
                    badge=_("Listening"),
                )
            else:
                self.header_bar.set_subtitle(_("WFD-Sink · NetworkManager Compatible"))
                self._set_status(
                    _("Ready to Receive Screen Mirroring"),
                    _(
                        "Your regular Wi-Fi connection remains managed by NetworkManager. "
                        "Start the receiver, then open Cast / Smart View on your Android phone or Win+K on Windows."
                    ),
                    badge=_("Idle"),
                )
        return False

    def _on_streaming_started(self, info: WfdSessionInfo) -> bool:
        self.main_stack.set_visible_child_name("player")
        self.fullscreen_button.set_sensitive(True)
        self.header_bar.set_subtitle(
            _("Mirroring {} ({})").format(self._current_peer_name, info.source_ip)
        )
        self.stream_info_label.set_text(
            f"{self._current_peer_name} · {info.video_format} · UDP :{info.rtp_port}"
        )
        self._inhibit_screen()
        if self._receiver_active:
            self.p2p.set_session_busy(True)
        if self.auto_fullscreen_switch.get_active():
            self._set_fullscreen(True)
        return False

    def _on_video_resolution(self, width: int, height: int) -> bool:
        self._append_log(f"Decoded video caps: {width}x{height}")
        return False

    def _on_media_stats(self, st: dict) -> bool:
        res = f"{st['width']}x{st['height']}" if st["width"] and st["height"] else _("Waiting for frames...")
        self.stream_info_label.set_text(
            f"{self._current_peer_name} ({self._current_source_ip}) · {res} · {st['kbps']:.0f} kbps · {st['packets']} pkt"
        )
        return False

    def _on_need_idr(self) -> bool:
        if self.rtsp is not None and self.rtsp.state == RtspState.STREAMING:
            self.rtsp.request_idr()
        return False

    def _on_idr_clicked(self, _btn) -> None:
        if self.rtsp is not None:
            self.rtsp.request_idr()

    def _on_rotate_clicked(self, _btn) -> None:
        if self.media is not None:
            deg = self.media.rotate_cw()
            self._append_log(f"Video rotation -> {deg} deg")

    # ------------------------------------------------------------------ #
    # Audio, Fullscreen & Touch HUD, Dialogs, Logs
    # ------------------------------------------------------------------ #

    def _on_volume_changed(self, scale: Gtk.Scale) -> None:
        if self.media is not None:
            self.media.set_volume(scale.get_value() / 100.0)

    def _on_mute_toggled(self, check: Gtk.CheckButton) -> None:
        muted = check.get_active()
        if self.media is not None:
            self.media.set_muted(muted)
        self.hud_mute_button.set_label(_("Unmute") if muted else _("Mute"))

    def _on_hud_mute_clicked(self, _btn) -> None:
        self.mute_check.set_active(not self.mute_check.get_active())

    def toggle_fullscreen(self) -> None:
        self._set_fullscreen(not self._is_fullscreen)

    def _set_fullscreen(self, enabled: bool) -> None:
        self._is_fullscreen = enabled
        if enabled:
            self.window.fullscreen()
            self.header_bar.hide()
            self.player_bar.hide()
            self._show_touch_hud()
        else:
            self._cancel_hud_timer()
            self.touch_hud_revealer.set_reveal_child(False)
            self.window.unfullscreen()
            self.header_bar.show()
            self.player_bar.show()

    def _show_touch_hud(self) -> None:
        if not self._is_fullscreen:
            return
        self.touch_hud_revealer.set_reveal_child(True)
        self._cancel_hud_timer()
        self._hud_timer_id = GLib.timeout_add_seconds(4, self._hide_touch_hud)

    def _hide_touch_hud(self) -> bool:
        self._hud_timer_id = None
        if self._is_fullscreen:
            self.touch_hud_revealer.set_reveal_child(False)
        return False

    def _cancel_hud_timer(self) -> None:
        if self._hud_timer_id is not None:
            GLib.source_remove(self._hud_timer_id)
            self._hud_timer_id = None

    def _on_key_press(self, _widget, event) -> bool:
        if event.keyval == Gdk.KEY_F11 and self.main_stack.get_visible_child_name() == "player":
            self.toggle_fullscreen()
            return True
        if event.keyval == Gdk.KEY_Escape and self._is_fullscreen:
            self._set_fullscreen(False)
            return True
        return False

    def _on_video_button_press(self, _widget, event) -> bool:
        if self.main_stack.get_visible_child_name() != "player":
            return False
        if event.type == Gdk.EventType._2BUTTON_PRESS:
            self.toggle_fullscreen()
            return True
        if self._is_fullscreen:
            self._show_touch_hud()
        return False

    def _on_video_motion(self, _widget, _event) -> bool:
        if self._is_fullscreen:
            self._show_touch_hud()
        return False

    def _on_video_touch(self, _widget, _event) -> bool:
        if self._is_fullscreen:
            self._show_touch_hud()
        return False

    def _on_trusted_devices_clicked(self, _btn) -> None:
        self.menu_popover.popdown()
        dialog = Gtk.Dialog(
            title=_("Trusted Devices (ETAP / Classroom)"),
            transient_for=self.window,
            modal=True,
        )
        dialog.set_default_size(460, 320)
        dialog.add_buttons(_("Close"), Gtk.ResponseType.CLOSE)

        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_margin_start(14)
        box.set_margin_end(14)
        box.set_margin_top(12)
        box.set_margin_bottom(12)

        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.add(listbox)
        box.add(scroll)

        def _populate():
            for child in listbox.get_children():
                listbox.remove(child)
            devices = self.trusted_devices.list_all()
            if not devices:
                empty_lbl = Gtk.Label(label=_("No trusted devices saved yet."))
                empty_lbl.set_margin_top(24)
                empty_lbl.set_margin_bottom(24)
                listbox.add(empty_lbl)
            else:
                for mac, name in sorted(devices.items(), key=lambda kv: kv[1].lower()):
                    row = Gtk.ListBoxRow()
                    hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                    hbox.set_margin_start(8)
                    hbox.set_margin_end(8)
                    hbox.set_margin_top(6)
                    hbox.set_margin_bottom(6)
                    lbl = Gtk.Label(label=f"{name} ({mac})", xalign=0, hexpand=True)
                    rm_btn = Gtk.Button(label=_("Remove"))
                    rm_btn.connect("clicked", lambda _b, m=mac: (self.trusted_devices.remove(m), _populate()))
                    hbox.pack_start(lbl, True, True, 0)
                    hbox.pack_start(rm_btn, False, False, 0)
                    row.add(hbox)
                    listbox.add(row)
            listbox.show_all()

        _populate()
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _on_direct_connect_clicked(self, _btn) -> None:
        self.menu_popover.popdown()
        dialog = Gtk.Dialog(
            title=_("Direct RTSP Connect (LAN / Test)"),
            transient_for=self.window,
            modal=True,
        )
        dialog.add_buttons(_("Cancel"), Gtk.ResponseType.CANCEL, _("Connect"), Gtk.ResponseType.OK)
        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_margin_start(16)
        box.set_margin_end(16)
        box.set_margin_top(12)
        box.set_margin_bottom(12)

        grid = Gtk.Grid(column_spacing=10, row_spacing=8)
        ip_entry = Gtk.Entry(text="127.0.0.1")
        port_spin = Gtk.SpinButton.new_with_range(1, 65535, 1)
        port_spin.set_value(DEFAULT_WFD_CONTROL_PORT)
        grid.attach(Gtk.Label(label=_("Source IP:"), xalign=0), 0, 0, 1, 1)
        grid.attach(ip_entry, 1, 0, 1, 1)
        grid.attach(Gtk.Label(label=_("RTSP Port:"), xalign=0), 0, 1, 1, 1)
        grid.attach(port_spin, 1, 1, 1, 1)
        box.add(grid)
        dialog.show_all()

        resp = dialog.run()
        ip = ip_entry.get_text().strip()
        port = int(port_spin.get_value())
        dialog.destroy()
        if resp == Gtk.ResponseType.OK and ip:
            self._append_log(f"Direct RTSP connection requested -> {ip}:{port}")
            self.open_rtsp(ip, port, f"Direct ({ip})")

    def _on_logs_clicked(self, _btn) -> None:
        self.menu_popover.popdown()
        if self._log_dialog is None:
            dialog = Gtk.Dialog(
                title=_("Miracast Diagnostics & Logs"),
                transient_for=self.window,
                modal=False,
            )
            dialog.set_default_size(680, 420)
            dialog.add_buttons(_("Copy"), Gtk.ResponseType.APPLY, _("Close"), Gtk.ResponseType.CLOSE)

            scroll = Gtk.ScrolledWindow()
            scroll.set_vexpand(True)
            text_view = Gtk.TextView(editable=False, monospace=True)
            self._log_buffer = text_view.get_buffer()
            scroll.add(text_view)
            dialog.get_content_area().add(scroll)
            dialog.connect("response", self._on_log_dialog_response)
            dialog.connect("delete-event", lambda d, _e: d.hide() or True)
            self._log_dialog = dialog

        if self._log_buffer is not None:
            self._log_buffer.set_text("\n".join(self._logs))
        self._log_dialog.show_all()
        self._log_dialog.present()

    def _on_log_dialog_response(self, dialog: Gtk.Dialog, response_id: int) -> None:
        if response_id == Gtk.ResponseType.APPLY:
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text("\n".join(self._logs), -1)
        else:
            dialog.hide()

    def _on_about_clicked(self, _btn) -> None:
        self.menu_popover.popdown()
        self.about_dialog.run()
        self.about_dialog.hide()

    def _append_log(self, msg: str) -> bool:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        self._logs.append(line)
        if self._log_buffer is not None:
            self._log_buffer.set_text("\n".join(self._logs))
        return False

    def _inhibit_screen(self) -> None:
        if self._inhibit_cookie == 0:
            self._inhibit_cookie = self.application.inhibit(
                self.window,
                Gtk.ApplicationInhibitFlags.IDLE,
                _("Miracast screen mirroring is active"),
            )

    def _uninhibit_screen(self) -> None:
        if self._inhibit_cookie:
            self.application.uninhibit(self._inhibit_cookie)
            self._inhibit_cookie = 0

    def _show_error(self, title: str, message: str) -> None:
        dialog = Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.CLOSE,
            text=title,
        )
        dialog.format_secondary_text(message)
        dialog.run()
        dialog.destroy()

    def _on_delete_event(self, _widget, _event) -> bool:
        self._stop_all()
        return False
