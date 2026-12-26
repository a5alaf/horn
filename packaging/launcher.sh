#!/bin/sh
# Starts Horn with its own C library, so the version on this system does not matter.
# The library path is an argument and not a variable: programs that Horn starts must not get it.
# Steam loads its overlay into everything it starts. That needs the C library of the system, so only
# the game gets it back, in run_game().
if [ -n "${LD_PRELOAD:-}" ]; then
    export HORN_PRELOAD="$LD_PRELOAD"
    unset LD_PRELOAD
fi
here=$(dirname "$(readlink -f "$0")")
exec "$here/ld-linux-x86-64.so.2" --inhibit-cache --library-path "$here" "$here/horn.bin" "$@"
