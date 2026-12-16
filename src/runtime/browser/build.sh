#!/bin/sh
# Build diakonos-frame (and, with DKF_WITH_TEST_CLIENT=1, the test colour client).
#
# usage: build.sh OUT_DIR
#   OUT_DIR receives the binaries and the generated protocol glue. Use a temp dir.
# DKF_EXTRA_CFLAGS adds flags (for example -fsanitize=address,undefined for a sanitizer build).
# dependencies: cc (C11), pkg-config, wayland-scanner, wayland-client (libwayland-client).
# No other libraries: the IDE side needs no native code.
set -eu

if [ "$#" -ne 1 ]; then
    echo "usage: $0 OUT_DIR" >&2
    exit 1
fi
OUT=$1
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
CC=${CC:-cc}
WARN="-Wall -Wextra -Wshadow -Wformat=2 -Wstrict-prototypes -Wmissing-prototypes -Wno-unused-parameter -Werror"
FLAGS="-std=gnu11 -O2 -g -D_FORTIFY_SOURCE=2 -fstack-protector-strong $WARN ${DKF_EXTRA_CFLAGS:-}"

mkdir -p "$OUT/gen"
WAYLAND_CFLAGS=$(pkg-config --cflags wayland-client)
WAYLAND_LIBS=$(pkg-config --libs wayland-client)

gen() {
    xml=$1
    base=$(basename "$xml" .xml)
    wayland-scanner client-header "$xml" "$OUT/gen/$base-client-protocol.h"
    wayland-scanner private-code "$xml" "$OUT/gen/$base-client-protocol.c"
}
gen "$HERE/protocols/ext-image-capture-source-v1.xml"
gen "$HERE/protocols/ext-image-copy-capture-v1.xml"

$CC $FLAGS -I "$OUT/gen" -I "$HERE" $WAYLAND_CFLAGS -o "$OUT/diakonos-frame" \
    "$HERE/diakonos-frame.c" \
    "$OUT/gen/ext-image-capture-source-v1-client-protocol.c" \
    "$OUT/gen/ext-image-copy-capture-v1-client-protocol.c" \
    $WAYLAND_LIBS

if [ "${DKF_WITH_TEST_CLIENT:-0}" = 1 ]; then
    CLIENT_DIR="$ROOT/scripts/fixtures"
    wayland-scanner client-header "$CLIENT_DIR/protocols/xdg-shell.xml" "$OUT/gen/xdg-shell-client-protocol.h"
    wayland-scanner private-code "$CLIENT_DIR/protocols/xdg-shell.xml" "$OUT/gen/xdg-shell-client-protocol.c"
    $CC $FLAGS -I "$OUT/gen" $WAYLAND_CFLAGS -o "$OUT/diakonos-frame-colour-client" \
        "$CLIENT_DIR/diakonos-frame-colour-client.c" "$OUT/gen/xdg-shell-client-protocol.c" $WAYLAND_LIBS
fi

echo "built: $OUT/diakonos-frame"
