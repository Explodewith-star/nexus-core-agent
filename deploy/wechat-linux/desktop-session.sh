#!/bin/sh
set -eu

if [ "${1:-}" != connected ]; then
    exec dbus-run-session -- "$0" connected
fi

session="$XDG_RUNTIME_DIR/desktop.env"
tmp=$(mktemp "$XDG_RUNTIME_DIR/desktop.XXXXXX")
printf '%s\n' "$DISPLAY" "${XAUTHORITY:-$HOME/.Xauthority}" "$DBUS_SESSION_BUS_ADDRESS" > "$tmp"
mv -f "$tmp" "$session"
trap 'rm -f "$session"' EXIT
openbox
