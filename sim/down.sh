#!/usr/bin/env bash
# Remove every simulated service (usage-sim-*) and nothing else.
set -euo pipefail
ids=$(docker ps -aq --filter name='^usage-sim-')
[ -z "$ids" ] || docker rm -f $ids >/dev/null
echo "removed the simulated services"
