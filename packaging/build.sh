#!/bin/bash
# Builds every package into dist/. Run as a normal user on x86_64.
# Needs: docker, tar, ar, mksquashfs, curl, plus rpmbuild for .rpm and makepkg for Arch.
set -euo pipefail
cd "$(dirname "$0")/.."
SRC=$PWD
VERSION=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' horn.py)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
export PYTHONDONTWRITEBYTECODE=1
umask 022
mkdir -p dist
TARBALL=$SRC/dist/horn-$VERSION.tar.gz

python3 -m unittest -q

echo "== source"
tar czf "$TARBALL" --owner=0 --group=0 --transform "s|^|horn-$VERSION/|" \
    horn.py horn_gui.py horn_apps.py horn_launchers.py bug.png logo.png test_horn.py install.sh LICENSE README.md docs packaging

echo "== compile"
CACHE=${XDG_CACHE_HOME:-$HOME/.cache}/horn-build
APP=$WORK/horn-$VERSION-x86_64
mkdir -p "$CACHE/compile" "$APP/app" "$APP/packaging"
# --network host: some machines have no name lookup inside Docker's own network.
docker build -q --network host -t horn-build - < packaging/Dockerfile
docker run --rm --network none -v "$SRC:/src:ro" -v "$APP/app:/out" -v "$CACHE/compile:/cache" \
    -e OWNER="$(id -u):$(id -g)" horn-build bash -c \
    'trap "chown -R $OWNER /out /cache" EXIT; /src/packaging/bundle.sh' > "$WORK/compile.log" 2>&1 \
    || { tail -40 "$WORK/compile.log"; exit 1; }
[ "$("$APP/app/horn" --version)" = "$VERSION" ]
# Open every page, then the compiled window, on a screen in memory. LD_PRELOAD stands in for Steam's overlay.
docker run --rm --network none -v "$APP/app:/app:ro" -v "$SRC:/src:ro" horn-build sh -c \
    'GSK_RENDERER=cairo timeout 60 xvfb-run -a python3 /src/packaging/window_test.py 2>&1
     timeout 8 xvfb-run -a /app/horn 2>&1; [ $? = 124 ] && echo "window stayed open"
     LD_PRELOAD=/usr/lib/x86_64-linux-gnu/librt.so.1 /app/horn run -- sh -c "echo game started" -m 2>&1' > "$WORK/window.log" || true
if grep -q Traceback "$WORK/window.log" || [ "$(grep -cxE 'every page opened|window stayed open|game started' "$WORK/window.log")" != 3 ]; then
    cat "$WORK/window.log"; exit 1
fi

echo "== standalone tar.gz"
cp install.sh LICENSE README.md "$APP"
cp packaging/local.horn.Horn.{desktop,svg} packaging/horn{,-auto}.service "$APP/packaging"
STANDALONE=$SRC/dist/horn-$VERSION-x86_64.tar.gz
tar czf "$STANDALONE" --owner=0 --group=0 -C "$WORK" "horn-$VERSION-x86_64"

stage() { DESTDIR=$1 PREFIX=/usr "$APP/install.sh"; }

echo "== deb"
stage "$WORK/deb"
# Debian keeps licences here, and policy tools look for this exact name.
install -Dm644 LICENSE "$WORK/deb/usr/share/doc/horn/copyright"
rm -r "$WORK/deb/usr/share/licenses"
mkdir "$WORK/control"
cat > "$WORK/control/control" <<EOF
Package: horn
Version: $VERSION
Section: utils
Priority: optional
Architecture: amd64
Installed-Size: $(du -sk "$WORK/deb" | cut -f1)
Depends: pkexec | policykit-1
Recommends: iw, ethtool
Homepage: https://github.com/a5alaf/horn
Maintainer: Horn contributors <horn@example.invalid>
Description: Free, reversible Linux performance tuner
 Horn changes kernel, CPU, memory, storage, network and input settings for
 speed and low latency, and can put every original value back.
EOF
printf '#!/bin/sh\nsystemctl daemon-reload 2>/dev/null || true\nsystemctl try-restart horn-auto.service 2>/dev/null || true\n' > "$WORK/control/postinst"
{ printf '#!/bin/sh\nif [ "$1" = remove ]; then\n'; cat packaging/preremove.sh; echo fi; } \
    > "$WORK/control/prerm"
chmod 755 "$WORK/control/postinst" "$WORK/control/prerm"
(
    cd "$WORK"
    echo 2.0 > debian-binary
    tar cJf control.tar.xz --owner=0 --group=0 -C control .
    tar cJf data.tar.xz --owner=0 --group=0 -C deb .
    rm -f "$SRC/dist/horn_${VERSION}_amd64.deb"
    ar rc "$SRC/dist/horn_${VERSION}_amd64.deb" debian-binary control.tar.xz data.tar.xz
)

echo "== AppImage"
APPDIR=$WORK/AppDir
stage "$APPDIR"
cp packaging/local.horn.Horn.{desktop,svg} "$APPDIR"
ln -s local.horn.Horn.svg "$APPDIR/.DirIcon"
ln -s usr/lib/horn/horn "$APPDIR/AppRun"
RUNTIME=$CACHE/runtime-x86_64
RUNTIME_SHA256=617aa77314d57c8b8e4fae9c3f0b35af7b30d5529cb69e98f64f92510ed98a46
if [ ! -e "$RUNTIME" ]; then
    mkdir -p "$(dirname "$RUNTIME")"
    curl -fsSL -o "$RUNTIME.part" \
        https://github.com/AppImage/type2-runtime/releases/download/continuous/runtime-x86_64
    mv "$RUNTIME.part" "$RUNTIME"
fi
# Upstream replaces this file now and then. On a mismatch, check the new one before updating.
echo "$RUNTIME_SHA256  $RUNTIME" | sha256sum -c --quiet
mksquashfs "$APPDIR" "$WORK/app.squashfs" -all-root -noappend -comp zstd -quiet -no-progress
cat "$RUNTIME" "$WORK/app.squashfs" > "dist/Horn-$VERSION-x86_64.AppImage"
chmod 755 "dist/Horn-$VERSION-x86_64.AppImage"

if command -v rpmbuild >/dev/null; then
    echo "== rpm"
    mkdir -p "$WORK/rpm/SOURCES"
    cp "$STANDALONE" "$WORK/rpm/SOURCES"
    sed -e "s/@VERSION@/$VERSION/" -e "/@PREREMOVE@/{r packaging/preremove.sh
d}" packaging/horn.spec > "$WORK/horn.spec"
    rpmbuild -bb --quiet --define "_topdir $WORK/rpm" --define "_build_id_links none" \
        --define "__os_install_post %{nil}" --define "debug_package %{nil}" "$WORK/horn.spec"
    cp "$WORK"/rpm/RPMS/x86_64/*.rpm dist/
else
    echo "== rpm skipped: rpmbuild not found"
fi

if command -v makepkg >/dev/null; then
    echo "== Arch"
    mkdir "$WORK/arch"
    cp "$STANDALONE" "$WORK/arch"
    SUM=$(sha256sum "$STANDALONE" | cut -d' ' -f1)
    sed -e "s/@VERSION@/$VERSION/" -e "s/@SHA256@/$SUM/" packaging/PKGBUILD > "$WORK/arch/PKGBUILD"
    { echo 'pre_remove() {'; cat packaging/preremove.sh; echo '}'
      echo 'post_upgrade() { systemctl try-restart horn-auto.service 2>/dev/null || true; }'; } > "$WORK/arch/horn.install"
    # Plain .pkg.tar.zst, whatever the builder's own makepkg.conf says.
    (cd "$WORK/arch" && PKGDEST=$WORK/arch PKGEXT=.pkg.tar.zst makepkg -f --nodeps --noconfirm >makepkg.log 2>&1 \
        || { cat makepkg.log; exit 1; })
    cp "$WORK"/arch/*.pkg.tar.zst dist/
    # What someone needs to build it themselves or publish it to the AUR.
    mkdir -p dist/arch
    cp "$WORK/arch/PKGBUILD" "$WORK/arch/horn.install" dist/arch/
else
    echo "== Arch skipped: makepkg not found"
fi

(cd dist && sha256sum horn* Horn* > SHA256SUMS)
ls -l dist
