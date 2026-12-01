#!/usr/bin/env python3
"""Regression against the real server: count the requests again, independently, and compare with the dashboard.

The second count is done by awk on the server (not by the collector's Python), over the same log lines the
collector has read: for each container, lines stamped up to the collector's last-read timestamp.
It is read-only on the server: `docker logs` piped to awk, one SSH session, nothing written.

Compared: requests per container, per UTC hour and per status; Qwen input tokens per hour and output tokens per
container; then per Taiwan day against the numbers the page shows (data.json). Exit 0 only if all are equal.
"""
import collections, datetime as dt, json, os, subprocess, sys, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = os.environ.get("SSH_TARGET", "llm@10.20.30.23")
KEY = os.environ.get("SSH_KEY", str(Path.home() / ".ssh/id_ed25519"))
COLLECTOR, URL = "usage-dashboard-collector", "http://127.0.0.1:8090/data.json"

LLAMA_AWK = r'''
{ h = substr($1, 1, 13) }
/prompt eval time =/ { n[h]++; split($0, a, "prompt eval time ="); split(a[2], b, "/"); split(b[2], c, " "); tin[h] += c[1] }
/\|[ ]+eval time =/  { split($0, a, "eval time ="); split(a[2], b, "/"); split(b[2], c, " "); tout += c[1] }
/send_error/         { e[h]++ }
END { for (h in n) print "N", h, "ok", n[h], tin[h] + 0; for (h in e) print "N", h, "error", e[h], 0; print "TOUT", tout + 0 }
'''
NGINX_AWK = r'''
{
  if (split($0, q, "\"") < 3) next
  if (split(q[2], r, " ") != 3 || r[1] != "POST" || r[3] !~ /^HTTP\//) next
  split(q[3], s, " ")
  if (s[1] !~ /^[0-9][0-9][0-9]$/) next            # an nginx error-log line has ", upstream" here, not a status
  p = r[2]; sub(/\?.*/, "", p); gsub(/\/+/, "/", p); sub(/\/$/, "", p)
  if (p != "/v1/audio/transcriptions") next
  code = s[1] + 0
  st = (code >= 200 && code < 300) ? "ok" : (code == 499) ? "cancelled" : (code == 401 || code == 403) ? "unauthorized" : (code >= 500) ? "error" : "other"
  n[substr($1, 1, 13) " " st]++
}
END { for (k in n) print "N", k, n[k], 0; print "TOUT", 0 }
'''


def collector(code):
    return json.loads(subprocess.run(["docker", "exec", COLLECTOR, "python3", "-c", code], check=True, capture_output=True, text=True).stdout)


sources = collector("import sqlite3, json; c = sqlite3.connect('file:/data/usage.db?mode=ro', uri=True, timeout=30); "
                    "print(json.dumps([list(r) for r in c.execute('SELECT cid, name, service, last_ts FROM sources WHERE last_ts IS NOT NULL ORDER BY name')]))")
kinds = {s["id"]: s["kind"] for s in json.load(urllib.request.urlopen(URL, timeout=10))["services"]}

script = []
for cid, name, service, last_ts in sources:
    assert len(cid) == 64 and cid.isalnum() and len(last_ts) == 29, (cid, last_ts)
    prog = LLAMA_AWK if kinds[service] == "llama" else NGINX_AWK
    script.append(f"echo '@@SRC|{cid}'\ndocker logs --timestamps {cid} 2>&1 </dev/null | awk -v cut='{last_ts}Z' '$1 <= cut' | awk '{prog}'\necho \"@@END|{cid}|$?\"")
script.append("echo '@@DONE'")
ssh = ["ssh", "-F", "/dev/null", "-T", "-i", KEY, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", f"UserKnownHostsFile={ROOT / 'run/known_hosts'}", "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=10", TARGET, "sh -s"]
t0 = dt.datetime.now()
out = subprocess.run(ssh, input="\n".join(script), capture_output=True, text=True, timeout=600)
if "@@DONE" not in out.stdout: sys.exit(f"server recount did not finish: {out.stderr.strip() or out.stdout[-300:]}")

server = collections.Counter(); server_tin = collections.Counter(); server_tout = {}; cur = None
for line in out.stdout.splitlines():
    f = line.split()
    if line.startswith("@@SRC|"): cur = line.split("|")[1]
    elif line.startswith("@@END|"):
        if line.split("|")[2] != "0": sys.exit(f"recount failed for {cur[:12]}")
    elif f and f[0] == "N": server[cur, f[1], f[2]] += int(f[3]); server_tin[cur, f[1]] += int(f[4])
    elif f and f[0] == "TOUT": server_tout[cur] = int(f[1])

bad = []
def fail(msg): bad.append(msg); print("  MISMATCH " + msg)

print(f"regression against {TARGET} at {t0:%Y-%m-%d %H:%M:%S} (independent awk recount on the server, read-only, {(dt.datetime.now() - t0).total_seconds():.1f} s)")
day_server = collections.Counter(); totals = collections.defaultdict(collections.Counter)
for cid, name, service, last_ts in sources:
    q = ("import sqlite3, json; c = sqlite3.connect('file:/data/usage.db?mode=ro', uri=True, timeout=30); "
         f"r = c.execute(\"SELECT substr(ts,1,13), status, COUNT(*), COALESCE(SUM(tokens_in),0) FROM events WHERE cid='{cid}' AND ts <= '{last_ts}' GROUP BY 1, 2\").fetchall(); "
         f"t = c.execute(\"SELECT COALESCE(SUM(tokens_out),0) FROM events WHERE cid='{cid}' AND ts <= '{last_ts}'\").fetchone()[0]; print(json.dumps([r, t]))")
    rows, tout = collector(q)
    mine = {(h, st): n for h, st, n, _ in rows}; mine_tin = collections.Counter()
    for h, st, n, tin in rows: mine_tin[h] += tin
    theirs = {(h, st): n for (c, h, st), n in server.items() if c == cid}
    hours = sorted(set(mine) | set(theirs))
    diff = [(k, theirs.get(k, 0), mine.get(k, 0)) for k in hours if theirs.get(k, 0) != mine.get(k, 0)]
    tin_diff = [h for h in {h for h, _ in hours} if server_tin[cid, h] != mine_tin[h]]
    by_status = collections.Counter()
    for (h, st), n in theirs.items():
        by_status[st] += n; totals[service][st] += n
        local = dt.datetime.strptime(h, "%Y-%m-%dT%H") + dt.timedelta(hours=8)
        day_server[service, f"{local:%Y-%m-%d}", "ok" if st == "ok" else "fail"] += n
    print(f"  {name:26} {cid[:12]}  up to {last_ts[:19]}Z  server {dict(sorted(by_status.items()))}  "
          f"{len(hours)} hour/status buckets, {len(diff)} differ" + (f"; tokens in {sum(mine_tin.values()):,} out {tout:,}" if kinds[service] == "llama" else ""))
    for k, a, b in diff[:10]: fail(f"{name} {k}: server {a}, dashboard {b}")
    if tin_diff: fail(f"{name}: input tokens differ in hours {sorted(tin_diff)[:5]}")
    if server_tout.get(cid, 0) != tout: fail(f"{name}: output tokens server {server_tout.get(cid)}, dashboard {tout}")

data = json.load(urllib.request.urlopen(URL, timeout=10))
print("  per Taiwan day, server recount vs the page (data.json); today may be ahead on the page:")
for svc in data["services"]:
    s = svc["id"]; days = dict(zip(data["day"]["keys"], data["day"]["data"][s])); checked = 0
    for day, b in days.items():
        want = day_server[s, day, "ok"]; got = b["n"] if b else 0   # the page's n is completed (successful) requests
        want_fail = day_server[s, day, "fail"]; got_fail = sum(b["fail"].values()) if b else 0
        ok = (got >= want and got_fail >= want_fail) if day == data["today"] else (got == want and got_fail == want_fail)
        checked += 1
        if not ok: fail(f"{s} {day}: server {want} completed + {want_fail} failed, page {got} completed + {got_fail} failed")
    outside = sum(n for (x, d, k), n in day_server.items() if x == s and d not in days)
    t = totals[s]; n = sum(t.values())
    print(f"    {svc['label']:14} {checked} days checked; server total {n:,} = ok {t['ok']:,} + failed {n - t['ok']:,} {dict((k, v) for k, v in sorted(t.items()) if k != 'ok')}; "
          f"page total {svc['total']['n']:,} completed + {sum(svc['total']['fail'].values()):,} failed" + (f"; {outside} requests older than the page's {len(days)} days" if outside else ""))
    if svc["total"]["n"] < t["ok"] or sum(svc["total"]["fail"].values()) < n - t["ok"]: fail(f"{s}: page total is below the server recount")
print("RESULT: " + ("EXACT MATCH" if not bad else f"{len(bad)} mismatch(es)"))
sys.exit(1 if bad else 0)
