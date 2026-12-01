#!/usr/bin/env bash
# Save what both instances show right now.   snapshot.sh <label> [noshots]
# Output: acceptance/2026-11-19/obs/<label>/  (data.json, SQLite counts, ledger totals, container state, screenshots)
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
A=acceptance/2026-11-19; out="$A/obs/${1:?label}"; mkdir -p "$out"
date +%s.%N > "$out/epoch"; date '+%F %T %z' > "$out/time"
dump='import sqlite3, json
c = sqlite3.connect("file:/data/usage.db?mode=ro", uri=True, timeout=30)
print(json.dumps({"counts": [list(r) for r in c.execute("SELECT service, status, COUNT(*), COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0), SUM(status=\"ok\" AND tokens_out IS NULL) FROM events GROUP BY 1, 2 ORDER BY 1, 2")],
  "sources": [list(r) for r in c.execute("SELECT substr(cid,1,12), name, service, first_ts, last_ts, done, lines FROM sources ORDER BY name")],
  "meta": dict(c.execute("SELECT k, v FROM meta"))}, ensure_ascii=False, indent=1))'
for inst in prod:8090:usage-dashboard stg:8091:usage-dashboard-stg; do
  IFS=: read -r tag port name <<<"$inst"
  curl -fsS -m 10 "http://127.0.0.1:$port/data.json" -o "$out/$tag-data.json" 2>>"$out/errors.log" || echo "$tag: data.json not readable" >>"$out/errors.log"
  docker exec "$name-collector" python3 -c "$dump" > "$out/$tag-sqlite.json" 2>>"$out/errors.log" || echo "$tag: collector not running, SQLite not read" >>"$out/errors.log"
  docker logs --tail 40 "$name-collector" > "$out/$tag-collector.log" 2>&1
done
docker ps -a --filter name=usage- --format '{{.Names}}|{{.State}}|{{.Status}}|{{.Ports}}' | sort > "$out/containers.txt"
docker stats --no-stream --format '{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}' $(docker ps --filter name=usage- -q) > "$out/stats.txt" 2>/dev/null
if [ -f "$A/ledger.jsonl" ]; then
  python3 sim/loadgen.py totals > "$out/ledger-totals.json" 2>>"$out/errors.log"
  [ -s "$out/stg-sqlite.json" ] && python3 tools/reconcile.py --at "$(cat "$out/epoch")" --sqlite "$out/stg-sqlite.json" > "$out/reconcile.txt" 2>&1
fi
if [ "${2:-}" != noshots ]; then
  for inst in prod:8090 stg:8091; do
    IFS=: read -r tag port <<<"$inst"
    node tools/browser.mjs shot "http://127.0.0.1:$port/" "$out/$tag-1920-light.png" 1920 1080 2>>"$out/errors.log"
    node tools/browser.mjs shot "http://127.0.0.1:$port/" "$out/$tag-1920-dark.png" 1920 1080 dark 2>>"$out/errors.log"
    node tools/browser.mjs shot "http://127.0.0.1:$port/" "$out/$tag-390.png" 390 844 full 2>>"$out/errors.log"
  done
fi
echo "$out"
