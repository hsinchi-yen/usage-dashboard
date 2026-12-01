#!/usr/bin/env bash
# Rebuild check. A throwaway collector reads the simulated services' whole logs once, from nothing, and the result is
# compared with what the staging dashboard built up pass by pass (through kills, restarts, overlapping passes and
# window overflow). They must be equal for every container that still exists. Run it when no load is running.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
STG=usage-dashboard-stg-collector; IMAGE=local/usage-dashboard:2.1
docker exec "$STG" python3 /app/usage.py --once | tail -1
args=(); while IFS= read -r e; do args+=(-e "$e"); done < <(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$STG" | grep '^USAGE_')
docker volume create usage-dashboard-rb-data >/dev/null
docker run --rm --network none --user 0:0 --cap-drop ALL --cap-add CHOWN --entrypoint sh -v usage-dashboard-rb-data:/data "$IMAGE" -c 'chown usage:usage /data'
docker run --rm --name usage-dashboard-rb-collector --network none --read-only --tmpfs /tmp --tmpfs /www:uid=1001,gid=1001 \
  --cap-drop ALL --security-opt no-new-privileges --group-add "$(stat -c %g /var/run/docker.sock)" \
  -v /var/run/docker.sock:/var/run/docker.sock -v "$(command -v docker)":/usr/local/bin/docker:ro \
  -v usage-dashboard-rb-data:/data "${args[@]}" "$IMAGE" --once | tail -1
q='import sqlite3, json
c = sqlite3.connect("file:/data/usage.db?mode=ro", uri=True, timeout=30)
print(json.dumps([list(r) for r in c.execute("SELECT cid, service, status, COUNT(*), COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0) FROM events GROUP BY 1, 2, 3")]))'
rb=$(docker run --rm --network none --entrypoint python3 -v usage-dashboard-rb-data:/data "$IMAGE" -c "$q")
stg=$(docker exec "$STG" python3 -c "$q")
docker volume rm usage-dashboard-rb-data >/dev/null
existing=$(docker ps -a --no-trunc -q | tr '\n' ' ')
python3 - "$rb" "$stg" "$existing" <<'PY'
import json, sys
rb, stg, existing = json.loads(sys.argv[1]), json.loads(sys.argv[2]), set(sys.argv[3].split())
key = lambda rows: {(r[0], r[1], r[2]): tuple(r[3:]) for r in rows}
rb, stg = key(rb), key(stg); bad = 0
print(f"rebuild check: one full read gives {sum(v[0] for v in rb.values())} events; staging holds {sum(v[0] for v in stg.values())}")
for k in sorted(set(rb) | set(stg)):
    cid, svc, st = k; a, b = rb.get(k), stg.get(k)
    if cid not in existing:
        print(f"  {cid[:12]} {svc:7}{st:13} staging {b[0]:6d}   (container no longer exists; kept in staging, cannot be re-read)"); continue
    same = a == b; bad += not same
    print(f"  {cid[:12]} {svc:7}{st:13} full read {a}   staging {b}" + ("" if same else "   <-- differs"))
print("RESULT: " + ("EXACT MATCH for every existing container" if not bad else f"{bad} difference(s)"))
sys.exit(1 if bad else 0)
PY
