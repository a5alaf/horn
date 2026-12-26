#!/bin/bash
# Runs inside the container from packaging/Dockerfile; build.sh starts it.
# Compiles Horn to native code and puts it in /out with every library it needs, the C library too.
set -euo pipefail
export CCACHE_DIR=/cache/ccache NUITKA_CACHE_DIR=/cache/nuitka
LIB=/usr/lib/x86_64-linux-gnu
mkdir /work && cd /work
cp /src/horn.py /src/horn_gui.py /src/horn_apps.py /src/horn_launchers.py .
/nuitka/bin/python -m nuitka --standalone --lto=yes --include-module=horn_gui \
    --python-flag=no_docstrings,no_site --noinclude-pytest-mode=nofollow \
    --no-deployment-flag=self-execution \
    --output-filename=horn.bin horn.py
mv horn.dist app && cd app

# GTK is found through typelibs and the SVG loader is a plugin, so the compiler misses both.
cp $LIB/lib{gtk-4,cairo-gobject,pangocairo-1.0,pangoft2-1.0,rsvg-2}.so.? .
cp $LIB/gdk-pixbuf-2.0/2.10.0/loaders/libpixbufloader*svg.so .
find . -name '*.so*' -o -name horn.bin | xargs -n1 ldd | awk '$3 ~ /^\// {print $3}' | sort -u |
    while read -r lib; do [ -e "$(basename "$lib")" ] || cp -L "$lib" .; done
cp -L /lib64/ld-linux-x86-64.so.2 .
find . -name '*.so*' ! -name 'ld-linux*' -exec strip --strip-unneeded {} +
strip horn.bin
# Without folders in the names, the plugin is looked up next to the other libraries.
$LIB/gdk-pixbuf-2.0/gdk-pixbuf-query-loaders $LIB/gdk-pixbuf-2.0/2.10.0/loaders/*svg.so |
    sed -E 's|^"/.*/|"|' > loaders.cache

mkdir schemas fonts gio-modules
cp /usr/share/glib-2.0/schemas/org.gtk.gtk4.* schemas/ && glib-compile-schemas schemas && rm schemas/*.xml
cp /usr/share/fonts/truetype/dejavu/DejaVuSans{,-Bold}.ttf fonts/
cp /src/bug.png /src/logo.png /src/packaging/fonts.conf .
install -m755 /src/packaging/launcher.sh horn

# The libraries keep their own licences, which must travel with them.
mkdir licenses
find . -maxdepth 1 -name '*.so*' -printf '%f\n' | while read -r f; do
    dpkg -S "*/$f" 2>/dev/null | cut -d: -f1 || true
done | cat - <(printf '%s\n' python3-minimal python3-gi fonts-dejavu-core) | sort -u |
    while read -r p; do [ ! -e "/usr/share/doc/$p/copyright" ] || cp -L "/usr/share/doc/$p/copyright" "licenses/$p"; done
dpkg-query -W -f '${Package} ${Version}\n' $(ls licenses) > licenses/VERSIONS

find . -name '*.so*' ! -name 'ld-linux*' -o -name horn.bin | while read -r f; do
    ./ld-linux-x86-64.so.2 --inhibit-cache --library-path . --list "$f"
done | awk '$3 ~ /^\/(usr|lib)/ || /not found/ {print "not bundled: " $0; bad=1} END {exit bad}'
chmod -R u=rwX,go=rX .
cp -a . /out/
