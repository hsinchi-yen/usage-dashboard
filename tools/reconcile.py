#!/usr/bin/env python3
"""Compare the load generator's ledger (what was really sent) with what the staging dashboard counted.

  reconcile.py                 final check after the load has stopped: every count and the Qwen tokens must be exact,
                               in SQLite and in data.json. Exit 0 only if everything matches.
  reconcile.py --until EPOCH   same, using only ledger rows finished by EPOCH (and events stamped by EPOCH)
  reconcile.py --at EPOCH [--lag 45] --sqlite FILE
                               check during the run: for each service and status,
                               ledger rows finished by EPOCH-lag  <=  counted  <=  ledger rows sent by EPOCH
"""
import argparse, collections, datetime as dt, json, subprocess, sys, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ap = argparse.ArgumentParser()
ap.add_argument("--ledger", default=str(ROOT / "acceptance/2026-11-19/ledger.jsonl"))
ap.add_argument("--until", type=float); ap.add_argument("--at", type=float); ap.add_argument("--lag", type=float, default=45)
ap.add_argument("--sqlite", help="a stg-sqlite.json saved by snapshot.sh")
ap.add_argument("--collector", default="usage-dashboard-stg-collector"); ap.add_argument("--url", default="http://127.0.0.1:8091/data.json")
a = ap.parse_args()
SERVICES, COUNTED = ("qwen", "tea", "breeze"), ("ok", "error", "cancelled", "unauthorized", "other")
rows = [r for r in map(json.loads, Path(a.ledger).read_text().splitlines() if Path(a.ledger).exists() else []) if "flood" not in r]
bad = []


def fail(msg): bad.append(msg); print("  MISMATCH " + msg)


def count(pred):
    c = collections.Counter()
    for r in rows:
        if r["expect"] != "none" and pred(r): c[r["service"], r["expect"]] += 1
    return c


unknown = [r for r in rows if r["expect"] == "unknown"]
if unknown: fail(f"{len(unknown)} ledger rows are 'unknown' (the test client failed; the truth for them is not known)")

if a.at:   # bounds while the load is running
    if not a.sqlite: sys.exit("--at needs --sqlite FILE")
    snap = json.loads(Path(a.sqlite).read_text())
    got = {(s, st): n for s, st, n, *_ in snap["counts"]}
    lo, hi = count(lambda r: r["done"] <= a.at - a.lag), count(lambda r: r["sent"] <= a.at)
    print(f"bounds at {dt.datetime.fromtimestamp(a.at):%H:%M:%S} (lag allowance {a.lag:.0f} s)")
    print(f"  {'service':8}{'status':14}{'finished before':>16}{'counted':>10}{'sent by now':>13}")
    for s in SERVICES:
        for st in COUNTED:
            l, g, h = lo[s, st], got.get((s, st), 0), hi[s, st]
            if l or g or h:
                print(f"  {s:8}{st:14}{l:16d}{g:10d}{h:13d}" + ("" if l <= g <= h else "   <-- outside"))
                if not l <= g <= h: fail(f"{s}/{st}: counted {g}, expected between {l} and {h}")
    extra = set(got) - {(s, st) for s in SERVICES for st in COUNTED}
    if extra: fail(f"unexpected service/status in SQLite: {sorted(extra)}")
    print("RESULT: " + ("within bounds" if not bad else f"{len(bad)} problem(s)"))
    sys.exit(1 if bad else 0)

# exact check
until = a.until
cut = f"{dt.datetime.fromtimestamp(until, dt.timezone.utc):%Y-%m-%dT%H:%M:%S.%f}" if until else "9"
sql = ("import sqlite3, json; c = sqlite3.connect('file:/data/usage.db?mode=ro', uri=True, timeout=30); "
       f"print(json.dumps([list(r) for r in c.execute(\"SELECT service, status, tokens_in, tokens_out FROM events WHERE ts <= '{cut}'\")]))")
events = json.loads(subprocess.run(["docker", "exec", a.collector, "python3", "-c", sql], check=True, capture_output=True, text=True).stdout)
want = count(lambda r: until is None or r["done"] <= until)
got = collections.Counter((s, st) for s, st, _, _ in events)
print(f"exact check: {len(rows)} ledger rows, {len(events)} counted events" + (f", cut-off {dt.datetime.fromtimestamp(until):%H:%M:%S}" if until else ""))
print(f"  {'service':8}{'status':14}{'ledger':>9}{'SQLite':>9}")
for key in sorted(set(want) | set(got)):
    print(f"  {key[0]:8}{key[1]:14}{want[key]:9d}{got[key]:9d}" + ("" if want[key] == got[key] else "   <-- differs"))
    if want[key] != got[key]: fail(f"{key[0]}/{key[1]}: ledger {want[key]}, SQLite {got[key]}")

# Qwen tokens: the same set of (in, out) pairs, not only the same totals
pairs_w = sorted((r["tokens_in"], r["tokens_out"]) for r in rows if r["service"] == "qwen" and r["expect"] == "ok" and (until is None or r["done"] <= until))
pairs_g = sorted((i, o) for s, st, i, o in events if s == "qwen" and st == "ok" and o is not None)
missing_out = sum(1 for s, st, i, o in events if s == "qwen" and st == "ok" and o is None)
print(f"  qwen tokens: ledger in {sum(p[0] for p in pairs_w):,} / out {sum(p[1] for p in pairs_w):,}; "
      f"SQLite in {sum(p[0] for p in pairs_g):,} / out {sum(p[1] for p in pairs_g):,}; ok rows without output tokens: {missing_out}")
if missing_out and until is None: fail(f"{missing_out} ok Qwen rows have no output tokens")
if until is None and pairs_w != pairs_g: fail("the Qwen (tokens_in, tokens_out) pairs differ between ledger and SQLite")

if until is None:   # the page's own numbers must equal SQLite
    data = json.load(urllib.request.urlopen(a.url, timeout=10))
    for svc in data["services"]:
        s, t = svc["id"], svc["total"]
        n_sql = got[s, "ok"]            # the page's "n" is completed (successful) requests; failures are listed apart
        fails_sql = {st: n for (x, st), n in got.items() if x == s and st != "ok"}
        day_sum = sum(b["n"] for b in data["day"]["data"][s] if b); week_sum = sum(b["n"] for b in data["weekly"]["data"][s] if b)
        day_fail = collections.Counter(); week_fail = collections.Counter()
        for b in data["day"]["data"][s]:
            if b: day_fail.update(b["fail"])
        for b in data["weekly"]["data"][s]:
            if b: week_fail.update(b["fail"])
        print(f"  data.json {s}: completed {t['n']}, failures {dict(sorted(t['fail'].items()))}, sum of days {day_sum}, sum of weeks {week_sum}")
        if dict(day_fail) != fails_sql or dict(week_fail) != fails_sql: fail(f"data.json {s}: failures summed over days {dict(day_fail)} / weeks {dict(week_fail)} != SQLite {fails_sql}")
        if t["n"] != n_sql: fail(f"data.json {s} completed {t['n']} != SQLite ok {n_sql}")
        if t["fail"] != fails_sql: fail(f"data.json {s} failures {t['fail']} != SQLite {fails_sql}")
        if day_sum != n_sql or week_sum != n_sql: fail(f"data.json {s}: days sum {day_sum}, weeks sum {week_sum}, SQLite {n_sql}")
        if s == "qwen" and (t["tin"], t["tout"]) != (sum(p[0] for p in pairs_g), sum(p[1] for p in pairs_g)):
            fail(f"data.json qwen tokens {t['tin']}/{t['tout']} != SQLite")
print("RESULT: " + ("EXACT MATCH" if not bad else f"{len(bad)} mismatch(es)"))
sys.exit(1 if bad else 0)
