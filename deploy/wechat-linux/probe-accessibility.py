"""Report the Linux pilot's accessibility metadata without reading message text."""

import argparse
import os
from collections import Counter, deque
from pathlib import Path

REPORTED_INTERFACES = ("Action", "Text", "EditableText", "Selection", "Table")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-nodes", type=int, default=20)
    parser.add_argument("--capabilities", action="store_true", help="Count supported interfaces.")
    parser.add_argument(
        "--session-file", type=Path, default=Path("/run/nexus-wechat-pilot/desktop.env")
    )
    args = parser.parse_args()
    if not 1 <= args.max_nodes <= 200:
        parser.error("--max-nodes must be between 1 and 200")

    session = args.session_file.read_text().splitlines()
    keys = ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS")
    os.environ.update(zip(keys, session, strict=True))

    import pyatspi  # type: ignore[import-not-found]
    from gi.repository import GLib

    desktop = pyatspi.Registry.getDesktop(0)
    clients = [app for app in desktop if "wechat" in (app.name or "").casefold()]
    print(f"WeChat applications exposed through AT-SPI: {len(clients)}")
    queue = deque(clients[: args.max_nodes])
    roles: Counter[str] = Counter()
    interfaces: Counter[str] = Counter()
    editable = 0
    with_id = 0
    while queue:
        item = queue.popleft()
        if item is None:
            continue
        try:
            role = item.getRoleName()
            if args.capabilities:
                interfaces.update(item.get_interfaces())
                editable += item.getState().contains(pyatspi.STATE_EDITABLE)
                get_id = getattr(item, "get_accessible_id", None)
                with_id += bool(get_id and get_id())
            remaining = args.max_nodes - sum(roles.values()) - len(queue) - 1
            if remaining:
                queue.extend(
                    item.getChildAtIndex(index) for index in range(min(item.childCount, remaining))
                )
        except GLib.Error:
            raise SystemExit("The accessibility tree changed during the probe.") from None
        roles[role] += 1
    for role, count in roles.most_common():
        print(f"{role}: {count}")
    if args.capabilities:
        print(f"Editable nodes: {editable}")
        print(f"Nodes with accessible ID: {with_id}")
        for name in REPORTED_INTERFACES:
            print(f"Interface {name}: {interfaces[name]}")


if __name__ == "__main__":
    main()
