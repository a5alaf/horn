#!/bin/sh
# ./install.sh              install to /usr/local
# ./install.sh --uninstall  revert every system tweak and remove Horn
# Package builds set DESTDIR and PREFIX: then files are only copied.
set -eu
cd "$(dirname "$0")"
DESTDIR=${DESTDIR:-}
PREFIX=${PREFIX:-/usr/local}
if [ -z "$DESTDIR" ] && [ "$(id -u)" != 0 ]; then
    exec sudo PREFIX="$PREFIX" ./install.sh "$@"
fi
ROOT=$DESTDIR$PREFIX
ID=local.horn.Horn
if [ "$PREFIX" = /usr ]; then UNITS=$DESTDIR/usr/lib/systemd/system
else UNITS=$DESTDIR/etc/systemd/system; fi

if [ "${1:-}" = --uninstall ]; then
    # set -e: if a revert fails, stop here and keep the saved originals.
    [ ! -e "$ROOT/bin/horn" ] || "$ROOT/bin/horn" reset
    systemctl disable --now horn.service horn-auto.service 2>/dev/null || true
    rm -rf "$ROOT/lib/horn" "$ROOT/share/licenses/horn" "$ROOT/share/doc/horn" /var/lib/horn
    rm -f "$ROOT/bin/horn" "$ROOT/share/applications/$ID.desktop" \
        "$ROOT/share/icons/hicolor/scalable/apps/$ID.svg" "$UNITS/horn.service" "$UNITS/horn-auto.service"
    systemctl daemon-reload || true  # no systemd: only the boot service is missing
    echo "Horn removed and system tweaks reverted."
    exit 0
fi

rm -rf "$ROOT/lib/horn"  # files of an older version could get mixed in
if [ -d app ]; then  # the standalone version
    install -d "$ROOT/lib/horn"
    cp -R app/. "$ROOT/lib/horn/"
    START=horn
else
    install -Dm755 horn.py "$ROOT/lib/horn/horn.py"
    install -Dm644 horn_gui.py "$ROOT/lib/horn/horn_gui.py"
    install -Dm644 -t "$ROOT/lib/horn" horn_apps.py horn_launchers.py bug.png logo.png
    START=horn.py
fi
install -Dm644 LICENSE "$ROOT/share/licenses/horn/LICENSE"
install -Dm644 README.md "$ROOT/share/doc/horn/README.md"
install -Dm644 packaging/$ID.desktop "$ROOT/share/applications/$ID.desktop"
install -Dm644 packaging/$ID.svg "$ROOT/share/icons/hicolor/scalable/apps/$ID.svg"
install -d "$ROOT/bin" "$UNITS"
ln -sf "../lib/horn/$START" "$ROOT/bin/horn"
for unit in horn horn-auto; do
    sed "s|@PREFIX@|$PREFIX|" packaging/$unit.service > "$UNITS/$unit.service"
    chmod 644 "$UNITS/$unit.service"
done

if [ -z "$DESTDIR" ]; then
    systemctl daemon-reload || true  # no systemd: only the boot service is missing
    systemctl try-restart horn-auto.service 2>/dev/null || true
    echo "Installed. Nothing has been changed yet. Start it with: horn"
fi
