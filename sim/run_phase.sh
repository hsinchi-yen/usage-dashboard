#!/usr/bin/env bash
# One step of the sustained run: load plus its timed disturbances. Each phase takes 5 minutes.
#   bash run_phase.sh 1|2|3|4|5|gap|6      (order: 1 2 3 4 5 gap 6; one at a time)
# Start, end and exit code are also appended to acceptance/2026-11-19/obs/phases.log.
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")"
LOG=../acceptance/2026-11-19/obs/phases.log; mkdir -p "$(dirname "$LOG")"
exec 9>"../acceptance/2026-11-19/obs/.phase.lock"
flock -n 9 || { echo "run_phase.sh: another phase is still running; wait for it to end" >&2; exit 3; }
note() { echo "$(date '+%T') $*" | tee -a "$LOG"; }
if [ "${1:-}" = gap ]; then note "gap start"; bash chaos.sh gap 2>&1 | tee -a "$LOG"; rc=${PIPESTATUS[0]}; note "gap end (exit $rc)"; exit "$rc"; fi
case "${1:-}" in 1|2|3|4|5|6) ;; *) echo "usage: run_phase.sh 1|2|3|4|5|gap|6" >&2; exit 2 ;; esac
note "phase $1 start"
bash chaos.sh "$1" 2>&1 | tee -a "$LOG" & c=$!
python3 loadgen.py --phase "$1" --seconds "$(python3 -c "print(300*${K:-1})")"; rc=$?
wait $c
note "phase $1 end (loadgen exit $rc)"
exit $rc
