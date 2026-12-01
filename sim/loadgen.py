#!/usr/bin/env python3
"""Load generator for the simulated services (usage-sim-*). It never talks to the real LLM server.

  python3 loadgen.py --phase 1..6 [--seconds 300]      one phase of the 30-minute run
  python3 loadgen.py send --service tea --n 40 --parallel 40 [--kind ok|401|403|429|500|503|abort|wrongpath|models|get]
  python3 loadgen.py send --service qwen --n 24 --parallel 24 [--fail] [--ms 800] [--split-ms 3000]

Every request is appended to the ledger (one JSON line) when it finishes:
  {"service","phase","sent","done","http","expect","tokens_in","tokens_out"}
"expect" is the status the dashboard must record: ok, error, cancelled, unauthorized, other, or
"none" for a request that must not be counted. "unknown" means the client itself failed (a test defect).
"""
import argparse, collections, http.client, json, os, random, signal, sys, threading, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LEDGER = Path(os.environ.get("USAGE_LEDGER") or HERE.parent / "acceptance/2026-11-19/ledger.jsonl")
PORTS = {"qwen": 18000, "tea": 18001, "breeze": 18002}
ASR_PATH = "/v1/audio/transcriptions"
AUDIO = b"RIFF" + bytes(2044)                       # a 2 KB stand-in for an audio file
CHAT = json.dumps({"model": "sim-qwen", "messages": [{"role": "user", "content": "ping"}]}).encode()

# kind -> (what the dashboard must record, method, path, X-Sim-Status)
ASR_KINDS = {
    "ok": ("ok", "POST", ASR_PATH, None), "401": ("unauthorized", "POST", ASR_PATH, 401),
    "403": ("unauthorized", "POST", ASR_PATH, 403), "429": ("other", "POST", ASR_PATH, 429),
    "500": ("error", "POST", ASR_PATH, 500), "503": ("error", "POST", ASR_PATH, 503),
    "abort": ("cancelled", "POST", ASR_PATH, None),              # the client hangs up first: nginx logs 499
    "wrongpath": ("none", "POST", "/v1/audio/transcription", None),
    "models": ("none", "GET", "/v1/models", None), "get": ("none", "GET", ASR_PATH, None),
}
MIX_OK = [("ok", 1.0)]
MIX_F = [("ok", .60), ("401", .05), ("403", .05), ("500", .05), ("503", .05), ("429", .05), ("abort", .05),
         ("wrongpath", .04), ("models", .03), ("get", .03)]

lock = threading.Lock()
stop = threading.Event()        # set by SIGTERM / Ctrl-C: send nothing new, let requests in flight finish and be recorded
tally = collections.Counter()
ledger = None


def record(service, phase, sent, http, expect, tin=None, tout=None):
    row = {"service": service, "phase": phase, "sent": round(sent, 6), "done": round(time.time(), 6),
           "http": http, "expect": expect, "tokens_in": tin, "tokens_out": tout}
    with lock:
        tally[service, expect] += 1
        ledger.write(json.dumps(row) + "\n"); ledger.flush()


def asr(service, phase, kind, ms=None, write=True):
    expect, method, path, status = ASR_KINDS[kind]
    headers = {"Content-Type": "audio/wav", "X-Sim-Ms": str(ms if ms is not None else random.randint(50, 400))}
    if status: headers["X-Sim-Status"] = str(status)
    sent, code = time.time(), -1
    conn = http.client.HTTPConnection("127.0.0.1", PORTS[service], timeout=60)
    try:
        if kind == "abort":
            headers["X-Sim-Ms"] = "3000"
            conn.request(method, path, AUDIO, headers)
            time.sleep(0.3); code = 0                # close without reading the answer
        else:
            conn.request(method, path, AUDIO if method == "POST" else None, headers)
            r = conn.getresponse(); r.read(); code = r.status
            if expect != "none":                     # what the gateway really answered decides what must be counted
                real = ("ok" if 200 <= code < 300 else "unauthorized" if code in (401, 403) else "error" if code >= 500 else "other")
                if real != expect:
                    with lock: tally[service, f"answered {code} where {expect} was asked for"] += 1
                    expect = real
    except OSError:
        expect = "unknown"
    finally:
        conn.close()
    if write: record(service, phase, sent, code, expect)
    return code


def qwen(phase, fail=False, ms=None, split=0):
    tin, tout = random.randint(50, 4000), random.randint(10, 2000)
    headers = {"Content-Type": "application/json", "X-Sim-Tokens-In": str(tin), "X-Sim-Tokens-Out": str(tout),
               "X-Sim-Ms": str(ms if ms is not None else random.randint(200, 1200))}
    if fail: headers["X-Sim-Fail"] = "1"
    if split: headers["X-Sim-Split-Ms"] = str(split)
    sent, code, expect = time.time(), -1, "unknown"
    conn = http.client.HTTPConnection("127.0.0.1", PORTS["qwen"], timeout=180)
    try:
        conn.request("POST", "/v1/chat/completions", CHAT, headers)
        r = conn.getresponse(); body = json.loads(r.read()); code = r.status
        if code == 200 and not fail and (body["usage"]["prompt_tokens"], body["usage"]["completion_tokens"]) == (tin, tout):
            expect = "ok"
        elif code == 500 and fail:
            expect = "error"
    except (OSError, ValueError, KeyError):
        pass
    finally:
        conn.close()
    ok = expect == "ok"
    record("qwen", phase, sent, code, expect, tin if ok else None, tout if ok else None)
    return code


def pick(mix):
    return random.choices([k for k, _ in mix], [w for _, w in mix])[0]


def loop(until, fn, think=(0, 0)):
    while time.time() < until and not stop.is_set():
        fn()
        if think[1]: time.sleep(random.uniform(*think))


def spawn(threads, n, until, fn, think=(0, 0)):
    for _ in range(n):
        t = threading.Thread(target=loop, args=(until, fn, think), daemon=True); t.start(); threads.append(t)


def run_phase(p, seconds):
    """The six phases of the sustained run. Times scale with --seconds (default 300 each)."""
    t0, k = time.time(), seconds / 300
    end, th = t0 + seconds, []
    q_mixed = lambda: qwen(p, fail=random.random() < .10, split=random.randint(300, 2500) if random.random() < .20 else 0)
    if p == 1:      # baseline: light use
        spawn(th, 2, end, lambda: qwen(p), (.5, 1.5))
        spawn(th, 2, end, lambda: asr("tea", p, "ok"), (.3, 1.0))
        spawn(th, 1, end, lambda: asr("breeze", p, "ok"), (.3, 1.0))
    elif p == 2:    # 16 clients on 4 slots; busy gateways; a burst of 20 identical requests every 30 s
        spawn(th, 16, end, lambda: qwen(p))
        for s in ("tea", "breeze"):
            spawn(th, 8, end, lambda s=s: asr(s, p, "ok"), (.1, .3))

        def bursts():
            while time.time() < end - 5 and not stop.wait(30 * k):
                b = [threading.Thread(target=asr, args=(s, p, "ok", 100)) for s in ("tea", "breeze") for _ in range(20)]
                for t in b: t.start()
                for t in b: t.join()
        t = threading.Thread(target=bursts, daemon=True); t.start(); th.append(t)
    elif p in (3, 4):   # failures of every class (the collector is disturbed from outside, see chaos.sh)
        spawn(th, 8, end, q_mixed)
        for s in ("tea", "breeze"):
            spawn(th, 6, end, lambda s=s: asr(s, p, pick(MIX_F)), (.1, .3))
    elif p == 5:    # counted traffic, then a flood of uncounted lines larger than the read window, then counted again
        spawn(th, 4, end, lambda: qwen(p))
        for s in ("tea", "breeze"):
            spawn(th, 4, t0 + 60 * k, lambda s=s: asr(s, p, pick(MIX_F)), (.1, .3))
        stop.wait(60 * k)
        flood, fth = collections.Counter(), []

        def one(s):
            asr(s, p, "models", 0, write=False)
            with lock: flood[s] += 1
        for s in ("tea", "breeze"):
            spawn(fth, 6, t0 + 240 * k, lambda s=s: one(s), (.03, .05))
        for t in fth: t.join()
        with lock:
            for s, n in flood.items():
                ledger.write(json.dumps({"service": s, "phase": p, "sent": round(t0 + 60 * k, 6), "done": round(time.time(), 6),
                                         "http": 200, "expect": "none", "tokens_in": None, "tokens_out": None, "flood": n}) + "\n")
                tally[s, "none (flood)"] += n
            ledger.flush()
        for s in ("tea", "breeze"):
            spawn(th, 4, end, lambda s=s: asr(s, p, pick(MIX_F)), (.1, .3))
    elif p == 6:    # soak, then one quiet minute so the last numbers can settle
        quiet = end - 60 * k
        spawn(th, 4, quiet, q_mixed)
        for s in ("tea", "breeze"):
            spawn(th, 4, quiet, lambda s=s: asr(s, p, pick(MIX_F)), (.1, .3))
    else:
        sys.exit("phase must be 1..6")
    for t in th: t.join()
    stop.wait(max(0, end - time.time()))


def send(a):
    """A fixed number of requests of one kind, for exact checks."""
    def one():
        if a.service == "qwen": return qwen(a.phase, a.fail, a.ms if a.ms is not None else 300, a.split_ms)
        return asr(a.service, a.phase, a.kind, a.ms if a.ms is not None else 100)
    left, codes = [a.n], collections.Counter()

    def work():
        while True:
            with lock:
                if left[0] <= 0 or stop.is_set(): return
                left[0] -= 1
            c = one()
            with lock: codes[c] += 1
    th = [threading.Thread(target=work) for _ in range(min(a.parallel, a.n))]
    for t in th: t.start()
    for t in th: t.join()
    return dict(codes)


def totals():
    out, tok = collections.Counter(), collections.Counter()
    for line in (LEDGER.read_text().splitlines() if LEDGER.exists() else []):   # no ledger yet = nothing sent
        r = json.loads(line)
        if "flood" in r: continue
        out[f'{r["service"]}/{r["expect"]}'] += 1
        if r["expect"] == "ok" and r["service"] == "qwen":
            tok["tokens_in"] += r["tokens_in"]; tok["tokens_out"] += r["tokens_out"]
    return {"requests": dict(sorted(out.items())), "qwen": dict(tok)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", nargs="?", choices=["send", "totals"])
    ap.add_argument("--phase", type=int, default=0)
    ap.add_argument("--seconds", type=float, default=300)
    ap.add_argument("--service", choices=list(PORTS))
    ap.add_argument("--kind", choices=list(ASR_KINDS), default="ok")
    ap.add_argument("--n", type=int, default=1)
    ap.add_argument("--parallel", type=int, default=1)
    ap.add_argument("--ms", type=int)
    ap.add_argument("--split-ms", type=int, default=0)
    ap.add_argument("--fail", action="store_true")
    a = ap.parse_args()
    if a.mode == "totals":
        print(json.dumps(totals(), ensure_ascii=False, indent=1)); sys.exit(0)
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    ledger = open(LEDGER, "a")
    for sig in (signal.SIGTERM, signal.SIGINT): signal.signal(sig, lambda *_: stop.set())
    start = time.time()
    if a.mode == "send":
        if not a.service: ap.error("send needs --service")
        http_codes = send(a)
    else:
        http_codes = None
        run_phase(a.phase, a.seconds)
    ledger.close()
    out = {"phase": a.phase, "seconds": round(time.time() - start, 1), "started": round(start, 3), "ended": round(time.time(), 3),
           "this_run": {f"{s}/{e}": n for (s, e), n in sorted(tally.items())}, "ledger_totals": totals()}
    if http_codes is not None: out["http_codes"] = http_codes
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if stop.is_set(): print("stopped early by a signal; every request that was sent is in the ledger", file=sys.stderr)
    odd = {f"{s_}/{e}": n for (s_, e), n in tally.items() if e.startswith("answered ")}
    if odd: print(f"note: the simulated service did not answer as asked (recorded as what it really answered): {odd}", file=sys.stderr)
    sys.exit(1 if stop.is_set() or any(e == "unknown" for (_, e) in tally) else 0)
