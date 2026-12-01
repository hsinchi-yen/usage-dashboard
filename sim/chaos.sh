#!/usr/bin/env bash
# Timed disturbances for the sustained run. Touches only usage-dashboard-* and usage-sim-* containers.
#   chaos.sh 3     force a pass every 5 s; at 2:30 two forced passes at the same moment
#   chaos.sh 4     1:00 kill the staging collector, 1:40 start it; 2:00 restart the production collector;
#                  3:00 restart the staging collector; 3:30-4:30 force a pass every 0.3 s
#   chaos.sh 5     0:00 stop the staging collector; 4:30 start it (the logs grow past the read window meanwhile)
#   chaos.sh gap   collect everything, then restart usage-sim-qwen (task ids start again at 0) and
#                  recreate usage-sim-breeze (new container id, empty log)
# K scales the times (K=0.1 makes a 30-second rehearsal).
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")"
STG=usage-dashboard-stg-collector; PROD=usage-dashboard-collector; K=${K:-1}
t0=$(date +%s.%N)
at() { python3 -c "import time,sys; d=$t0+float(sys.argv[1])*$K-time.time(); time.sleep(max(0,d))" "$1"; }
say() { echo "$(date '+%T') chaos: $*"; }
once() { docker exec "$STG" python3 /app/usage.py --once 2>&1 | tail -1; }

case "${1:-}" in
  3)
    for s in $(seq 5 5 295); do
      at "$s"
      if [ "$s" = 150 ]; then say "two forced passes at once"; once & once & wait; else once >/dev/null & fi
    done; wait ;;
  4)
    at 60;  say "kill -9 staging collector"; docker kill -s KILL "$STG" >/dev/null
    at 100; say "start staging collector";   docker start "$STG" >/dev/null
    at 120; say "restart production collector"; docker restart -t 5 "$PROD" >/dev/null
    at 180; say "restart staging collector"; docker restart -t 5 "$STG" >/dev/null
    at 210; say "forced pass every 0.3 s for 60 s"; n=0
    end=$(python3 -c "print($t0+270*$K)")
    while python3 -c "import time,sys; sys.exit(0 if time.time()<$end else 1)"; do once >/dev/null; n=$((n+1)); sleep 0.3; done
    say "$n forced passes done" ;;
  5)
    say "stop staging collector"; docker stop -t 5 "$STG" >/dev/null
    at 270; say "start staging collector"; docker start "$STG" >/dev/null ;;
  gap)
    say "collect everything first"; once
    say "restart usage-sim-qwen"; docker restart -t 2 usage-sim-qwen >/dev/null
    say "recreate usage-sim-breeze"; bash up.sh breeze >/dev/null
    for u in http://127.0.0.1:18000/health http://127.0.0.1:18002/v1/models; do
      for _ in $(seq 40); do curl -fsS -o /dev/null "$u" 2>/dev/null && break; sleep 0.25; done
    done
    say "simulated services are back"; docker ps --filter name=usage-sim- --format '  {{.Names}} {{.Status}}' ;;
  1|2|6) : ;;   # no disturbance in these phases
  *) echo "usage: chaos.sh 3|4|5|gap" >&2; exit 2 ;;
esac
