#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import subprocess
from setuptools import setup


def create_mo_files():
    podir = "po"
    mo = []
    if not os.path.isdir(podir):
        return mo
    for po in os.listdir(podir):
        if po.endswith(".po"):
            lang = po[:-3]
            lc_dir = os.path.join(podir, lang, "LC_MESSAGES")
            os.makedirs(lc_dir, exist_ok=True)
            mo_file = os.path.join(lc_dir, "pardus-miracast-sink.mo")
            subprocess.check_call(["msgfmt", os.path.join(podir, po), "-o", mo_file])
            mo.append((f"/usr/share/locale/{lang}/LC_MESSAGES", [mo_file]))
    return mo


version = "0.1.0"
changelog = "debian/changelog"
if os.path.exists(changelog):
    with open(changelog, encoding="utf-8") as f:
        head = f.readline()
    try:
        version = head.split("(")[1].split(")")[0].split("-")[0]
    except IndexError:
        version = "0.1.0"
    os.makedirs("src", exist_ok=True)
    with open("src/__version__", "w", encoding="utf-8") as f:
        f.write(version)

data_files = [
    ("/usr/bin", ["pardus-miracast-sink"]),
    ("/usr/share/applications", ["data/tr.org.pardus.miracast-sink.desktop"]),
    ("/usr/share/metainfo", ["data/tr.org.pardus.miracast-sink.metainfo.xml"]),
    (
        "/usr/share/polkit-1/actions",
        ["data/tr.org.pardus.pkexec.pardus-miracast-sink.policy"],
    ),
    (
        "/usr/share/icons/hicolor/scalable/apps",
        ["data/tr.org.pardus.miracast-sink.svg"],
    ),
    ("/usr/share/pardus/pardus-miracast-sink/ui", ["ui/MainWindow.glade"]),
    ("/usr/share/pardus/pardus-miracast-sink/css", ["css/style.css"]),
    (
        "/usr/share/pardus/pardus-miracast-sink/data",
        ["data/tr.org.pardus.miracast-sink.svg"],
    ),
    (
        "/usr/share/pardus/pardus-miracast-sink/src",
        [
            "src/Main.py",
            "src/MainWindow.py",
            "src/__version__",
        ],
    ),
        (
        "/usr/share/pardus/pardus-miracast-sink/src/wfd",
        [
            "src/wfd/__init__.py",
            "src/wfd/wfd_ie.py",
            "src/wfd/rtsp_session.py",
            "src/wfd/trusted_devices.py",
        ],
    ),
    (
        "/usr/share/pardus/pardus-miracast-sink/src/media",
        [
            "src/media/__init__.py",
            "src/media/gstreamer_sink.py",
        ],
    ),
    (
        "/usr/share/pardus/pardus-miracast-sink/src/p2p",
        [
            "src/p2p/__init__.py",
            "src/p2p/p2p_controller.py",
            "src/p2p/nm_coexistence.py",
            "src/p2p/wfd_p2p_daemon.py",
        ],
    ),
    (
        "/usr/libexec/pardus-miracast-sink",
        ["src/p2p/wfd_p2p_daemon.py"],
    ),
] + create_mo_files()

setup(
    name="pardus-miracast-sink",
    version=version,
    packages=[],
    data_files=data_files,
    description="Wi-Fi Display (Miracast) Receiver / Sink application for Pardus",
    license="GPL-3.0-or-later",
    keywords="pardus, miracast, wfd-sink, wifi-display, screen-mirroring",
)
