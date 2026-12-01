#!/usr/bin/env bash
# Record the sustained run: container statistics every 30 s and a full snapshot (numbers + screenshots) every 150 s.
#   bash tools/recorder.sh [seconds=1980] [snapshot-every=150]
# Writes acceptance/2026-11-19/obs/stats.log and obs/tMMmSS/ (see snapshot.sh). Reads only; changes nothing.
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
A=acceptance/2026-11-19; mkdir -p "$A/obs"
total=${1:-1980}; every=${2:-150}; t0=$(date +%s); n=0; tick=0
while :; do
  el=$(( $(date +%s) - t0 )); [ "$el" -ge "$total" ] && break
  { date '+%T'; docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}} {{.PIDs}}' | grep -E 'usage-|sitaskai|rma' | sort
    echo "loadavg $(cat /proc/loadavg)"
    echo "ssh-to-server $(ss -tn | grep -c '10.20.30.23:22')  to-model-ports $(ss -tn | grep -cE '10\.20\.30\.23:800[0-2]')"
    echo "restarts $(docker inspect -f '{{.Name}}={{.RestartCount}}' usage-dashboard-collector usage-dashboard-web usage-dashboard-stg-collector usage-dashboard-stg-web 2>/dev/null | tr '\n' ' ')"
  } >> "$A/obs/stats.log" 2>&1
  if [ $((el / every)) -ge "$n" ]; then
    bash tools/snapshot.sh "$(printf 't%02dm%02d' $((el / 60)) $((el % 60)))" >/dev/null 2>&1; n=$((el / every + 1))
  fi
  tick=$((tick + 1)); wait_s=$(( t0 + tick * 30 - $(date +%s) )); [ "$wait_s" -gt 0 ] && sleep "$wait_s"
done
echo "recorder finished after $(( $(date +%s) - t0 )) s"
