#!/usr/bin/env bash
# Build dist/ramlimit-x86_64.AppImage with a bundled standalone Python,
# so the target system needs only systemd (no Python install).
# Usage: ./build-appimage.sh
set -euo pipefail

PY_RELEASE="${PY_RELEASE:-20261215}"
PY_VERSION="${PY_VERSION:-3.13.18}"
PY_TARBALL="cpython-${PY_VERSION}+${PY_RELEASE}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PY_RELEASE}/${PY_TARBALL}"
TOOL_URL="https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage"

ROOT="$(cd "$(dirname "$0")" && pwd)"
BUILD="$ROOT/build"
APPDIR="$BUILD/AppDir"
mkdir -p "$BUILD/cache" "$ROOT/dist"
rm -rf "$APPDIR"

[ -f "$BUILD/cache/$PY_TARBALL" ] || curl -fL -o "$BUILD/cache/$PY_TARBALL" "$PY_URL"
[ -x "$BUILD/cache/appimagetool" ] || {
  curl -fL -o "$BUILD/cache/appimagetool" "$TOOL_URL"
  chmod +x "$BUILD/cache/appimagetool"
}

mkdir -p "$APPDIR/usr/lib/ramlimit"
tar -xzf "$BUILD/cache/$PY_TARBALL" -C "$APPDIR/usr"   # -> usr/python

# trim what a terminal app never needs
PYLIB=$(echo "$APPDIR"/usr/python/lib/python3.*)
rm -rf "$APPDIR/usr/python/include" "$APPDIR/usr/python/share" \
       "$PYLIB"/{test,idlelib,tkinter,turtledemo,ensurepip,lib2to3,pydoc_data,venv} \
       "$PYLIB"/lib-dynload/_tkinter* "$PYLIB"/config-* \
       "$APPDIR"/usr/python/lib/{libtcl*,libtk*,tcl*,tk*,itcl*,thread*}
find "$APPDIR/usr/python" -name __pycache__ -prune -exec rm -rf {} +

install -m755 "$ROOT/ramlimit.py" "$APPDIR/usr/lib/ramlimit/"
install -m644 "$ROOT/ramlimit_tui.py" "$APPDIR/usr/lib/ramlimit/"
install -m755 "$ROOT/packaging/AppRun" "$APPDIR/AppRun"
install -m644 "$ROOT/packaging/ramlimit.desktop" "$APPDIR/"
install -m644 "$ROOT/packaging/ramlimit.svg" "$APPDIR/ramlimit.svg"
ln -sf ramlimit.svg "$APPDIR/.DirIcon"
"$APPDIR/usr/python/bin/python3" -m compileall -q "$APPDIR/usr/python/lib" "$APPDIR/usr/lib/ramlimit" >/dev/null

ARCH=x86_64 "$BUILD/cache/appimagetool" --appimage-extract-and-run -n "$APPDIR" "$ROOT/dist/ramlimit-x86_64.AppImage"
echo "built: $ROOT/dist/ramlimit-x86_64.AppImage"
