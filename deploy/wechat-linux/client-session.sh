#!/bin/sh
set -eu

session="$XDG_RUNTIME_DIR/desktop.env"
for _ in $(seq 1 30); do
    if [ -s "$session" ]; then
        {
            IFS= read -r DISPLAY
            IFS= read -r XAUTHORITY
            IFS= read -r DBUS_SESSION_BUS_ADDRESS
        } < "$session"
        export DISPLAY XAUTHORITY DBUS_SESSION_BUS_ADDRESS
        if xdpyinfo >/dev/null 2>&1; then
            exec /usr/bin/wechat
        fi
    fi
    sleep 1
done
echo "Pilot desktop was unavailable after 30 seconds" >&2
exit 1
