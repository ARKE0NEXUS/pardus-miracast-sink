#!/bin/bash
set -e
xgettext -o po/pardus-miracast-sink.pot --from-code=UTF-8 \
    src/Main.py src/MainWindow.py ui/MainWindow.glade
for po in po/*.po; do
    msgmerge --update "$po" po/pardus-miracast-sink.pot
done
