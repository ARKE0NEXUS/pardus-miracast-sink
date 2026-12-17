#!/usr/bin/python3
"""Application entrypoint for Pardus Miracast Receiver (WFD-Sink)."""

import sys
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

from MainWindow import MainWindow


class Application(Gtk.Application):
    def __init__(self, autostart: bool = False, *args, **kwargs):
        super().__init__(
            *args,
            application_id="tr.org.pardus.miracast-sink",
            flags=Gio.ApplicationFlags.FLAGS_NONE,
            **kwargs,
        )
        self.window = None
        self.autostart = autostart
        GLib.set_prgname("tr.org.pardus.miracast-sink")

    def do_activate(self):
        if not self.window:
            self.window = MainWindow(self, autostart=self.autostart)
        else:
            self.window.window.present()


def main() -> int:
    autostart = "--autostart" in sys.argv
    gtk_argv = [arg for arg in sys.argv if arg != "--autostart"]
    app = Application(autostart=autostart)
    return app.run(gtk_argv)


if __name__ == "__main__":
    raise SystemExit(main())
