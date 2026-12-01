#!/usr/bin/env bash
# Remove the usage dashboard from this machine.
#
#   bash remove.sh                    stop and remove the production containers; the counted data is kept
#   bash remove.sh --purge            also delete the data volumes and the two images
#   bash remove.sh --staging          remove the test copy and its data (it only ever held simulated numbers)
#
# Only containers and volumes named usage-dashboard-* are touched.
set -euo pipefail
if [ "${1:-}" = "--staging" ]; then
  docker rm -f usage-dashboard-stg-collector usage-dashboard-stg-web >/dev/null 2>&1 || true
  docker volume rm usage-dashboard-stg-data usage-dashboard-stg-www >/dev/null 2>&1 || true
  echo "removed the staging copy"
  exit 0
fi
docker rm -f usage-dashboard-collector usage-dashboard-web >/dev/null 2>&1 || true
if [ "${1:-}" = "--purge" ]; then
  docker volume rm usage-dashboard-data usage-dashboard-www >/dev/null 2>&1 || true
  docker image rm local/usage-dashboard:2.0 local/usage-dashboard-web:2.0 >/dev/null 2>&1 || true
  echo "removed the dashboard, its data and its images"
else
  echo "removed the dashboard containers; data kept in volume usage-dashboard-data"
fi
