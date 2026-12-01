#!/usr/bin/env bash
# Recount the real server's requests independently (read-only) and compare with the dashboard. See regress_server.py.
exec python3 "$(dirname "$(readlink -f "$0")")/regress_server.py" "$@"
