#!/usr/bin/env python3
"""Turn on the gateway's Webapp on the given port, for every interface, in the main agent's config.

Run at every start, before the gateway: the app's face mustn't depend on a setting someone can
turn off. Only what differs is written, with Hermes's own `config set`.
"""

import sys


def main() -> None:
    port = int(sys.argv[1])
    if not 0 < port < 65536:
        raise SystemExit(f"umbrel-webapp: not a port: {sys.argv[1]!r}")
    from hermes_cli.config import read_user_config_raw, set_config_value

    current = (read_user_config_raw() or {}).get("webapp") or {}
    wanted = {"enabled": True, "host": "0.0.0.0", "port": port}
    for key, value in wanted.items():
        if current.get(key) != value:
            set_config_value(f"webapp.{key}", str(value).lower() if isinstance(value, bool) else str(value))


if __name__ == "__main__":
    main()
