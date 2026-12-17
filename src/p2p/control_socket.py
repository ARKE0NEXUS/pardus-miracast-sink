"""Unix-socket control channel between the P2P helper and the GTK window.

The helper listens. The window connects and sends one JSON object per line.
RTSP is not started here; the window opens that when a peer is ready.
"""

import json
import os
import socket
import struct
from typing import Callable, Optional

DEFAULT_SOCKET_PATH = "/run/pardus-miracast-sink/control.sock"


def socket_path() -> str:
    return os.environ.get("PARDUS_MIRACAST_SOCKET", DEFAULT_SOCKET_PATH)


def pop_lines(buf: bytearray) -> list[str]:
    lines = []
    while b"\n" in buf:
        idx = buf.index(b"\n")
        lines.append(bytes(buf[:idx]).decode("utf-8", "replace"))
        del buf[: idx + 1]
    return lines


def write_message(conn: socket.socket, payload: dict) -> None:
    conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


def peer_uid(conn: socket.socket) -> Optional[int]:
    """Return the connecting user's uid, or None when the OS cannot prove it."""
    if hasattr(socket, "SO_PEERCRED"):
        try:
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _pid, uid, _gid = struct.unpack("3I", raw[:12])
            return int(uid)
        except (OSError, struct.error):
            return None
    if hasattr(conn, "getpeereid"):
        try:
            uid, _gid = conn.getpeereid()
            return int(uid)
        except OSError:
            return None
    return None


def owner_uids() -> set[int]:
    """Find desktop users allowed to control the helper at connection time."""
    explicit = os.environ.get("PARDUS_MIRACAST_OWNER_UID", "").strip()
    if explicit.isdigit():
        return {int(explicit)}
    sudo_uid = os.environ.get("SUDO_UID", "").strip()
    if sudo_uid.isdigit() and int(sudo_uid) != 0:
        return {int(sudo_uid)}
    graphical = _active_graphical_uid()
    if graphical is not None:
        return {graphical}
    fallback = _single_logged_in_uid()
    return {fallback} if fallback is not None else set()


def allowed_uids() -> set[int]:
    uids = {os.geteuid()}
    uids.update(owner_uids())
    return uids


def _active_graphical_uid() -> Optional[int]:
    try:
        import dbus
    except ImportError:
        return None
    try:
        bus = dbus.SystemBus()
        manager = bus.get_object("org.freedesktop.login1", "/org/freedesktop/login1")
        sessions = manager.ListSessions(dbus_interface="org.freedesktop.login1.Manager")
    except Exception:
        return None
    for _sid, uid, _user, _seat, path in sessions:
        try:
            session = bus.get_object("org.freedesktop.login1", path)
            props = dbus.Interface(session, "org.freedesktop.DBus.Properties")
            active = bool(props.Get("org.freedesktop.login1.Session", "Active"))
            kind = str(props.Get("org.freedesktop.login1.Session", "Type"))
        except Exception:
            continue
        if active and kind in ("x11", "wayland", "mir"):
            return int(uid)
    return None


def _single_logged_in_uid() -> Optional[int]:
    """If logind has no graphical session, use the only non-root /run/user entry."""
    root = "/run/user"
    if not os.path.isdir(root):
        return None
    uids: list[int] = []
    for name in os.listdir(root):
        if not name.isdigit() or int(name) == 0:
            continue
        if os.path.isdir(os.path.join(root, name)):
            uids.append(int(name))
    if len(uids) == 1:
        return uids[0]
    return None


class ControlServer:
    """One controller at a time; each connection is checked by kernel uid."""

    def __init__(
        self,
        path: str,
        uid_provider: Optional[Callable[[], set[int]]] = None,
    ) -> None:
        self.path = path
        self._uid_provider = uid_provider
        self._srv: Optional[socket.socket] = None
        self._client: Optional[socket.socket] = None
        self._buf = bytearray()
        self._allowed: set[int] = set()
        self._on_line = None
        self._on_disconnect = None
        self._client_watched = False
        self._in_drop = False

    @property
    def server_socket(self) -> Optional[socket.socket]:
        return self._srv

    @property
    def client_socket(self) -> Optional[socket.socket]:
        return self._client

    def open(self, allowed: set[int]) -> None:
        self._allowed = {int(uid) for uid in allowed}
        self._allowed.add(0)
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, mode=0o755, exist_ok=True)
        if os.path.exists(self.path):
            os.unlink(self.path)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.path)
        try:
            # Login may happen after this system service starts. Peer credentials
            # authorize clients, so the socket must remain connectable until then.
            os.chmod(self.path, 0o666)
        except OSError:
            srv.close()
            try:
                os.unlink(self.path)
            except OSError:
                pass
            raise
        srv.listen(2)
        self._srv = srv

    def attach(self, on_line, on_disconnect=None) -> None:
        from gi.repository import GLib

        self._on_line = on_line
        self._on_disconnect = on_disconnect
        GLib.io_add_watch(
            self._srv.fileno(),
            GLib.PRIORITY_DEFAULT,
            GLib.IO_IN,
            self._glib_accept,
        )

    def accept_ready(self) -> None:
        if self._srv is None:
            return
        try:
            conn, _addr = self._srv.accept()
        except BlockingIOError:
            return

        if self._uid_provider is not None:
            try:
                self._allowed = {int(uid) for uid in self._uid_provider()}
            except Exception:
                # If logind cannot identify a user, only the helper itself is allowed.
                self._allowed = {os.geteuid()}
            self._allowed.add(os.geteuid())

        uid = peer_uid(conn)
        if uid is None or (uid not in self._allowed and uid != 0):
            self._reject(conn, "forbidden")
            return
        if self._client is not None:
            self._reject(conn, "busy")
            return

        self._client = conn
        self._buf = bytearray()
        self._client_watched = False

    def client_ready(self) -> None:
        conn = self._client
        if conn is None:
            return
        try:
            chunk = conn.recv(4096)
        except BlockingIOError:
            return
        except OSError:
            self._drop_client()
            return
        if not chunk:
            self._drop_client()
            return
        self._buf.extend(chunk)
        for line in pop_lines(self._buf):
            if line.strip() and self._on_line is not None:
                self._on_line(line)

    def send(self, payload: dict) -> None:
        conn = self._client
        if conn is None:
            return
        try:
            write_message(conn, payload)
        except OSError:
            self._drop_client()

    def close(self) -> None:
        self._drop_client()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        if self.path and os.path.exists(self.path):
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def _reject(self, conn: socket.socket, code: str) -> None:
        try:
            write_message(conn, {"event": "error", "code": code, "message": code})
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    def _glib_accept(self, _fd, _condition) -> bool:
        from gi.repository import GLib

        self.accept_ready()
        if self._client is not None and not self._client_watched:
            GLib.io_add_watch(
                self._client.fileno(),
                GLib.PRIORITY_DEFAULT,
                GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
                self._glib_client,
            )
            self._client_watched = True
        return True

    def _glib_client(self, _fd, condition) -> bool:
        from gi.repository import GLib

        if condition & GLib.IO_IN:
            self.client_ready()
        if self._client is None:
            return False
        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            self._drop_client()
            return False
        return True

    def _drop_client(self) -> None:
        if self._in_drop:
            return
        self._in_drop = True
        try:
            conn = self._client
            self._client = None
            self._client_watched = False
            self._buf = bytearray()
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            callback = self._on_disconnect
            if callback is not None:
                callback()
        finally:
            self._in_drop = False
