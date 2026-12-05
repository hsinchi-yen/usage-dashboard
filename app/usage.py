#!/usr/bin/env python3
"""Count Qwen / ASR requests from Docker logs into SQLite and render a static dashboard.

Runs in the usage-dashboard-collector container on the dashboard host, not on the LLM server.
Each pass asks the source host for the log lines written since the previous pass
(`ssh` + `docker logs --since`), keeps one row per request, and rewrites the page.
Every event has a unique key, so reading a line twice never counts it twice.

  /data  SQLite state (named volume)
  /www   index.html, data.json and the logo (named volume), served read-only by the web container

The commands sent to the source host are `docker ps` and `docker logs`, one fixed, read-only temperature
query in every pass (TEMP_SCRIPT below: nvidia-smi --query-gpu and the CPU sensor file under /sys/class/hwmon), plus one
fixed, read-only hardware query a day (HW_SCRIPT below: lscpu, lsblk, df, udevadm info, nvidia-smi --query-gpu and a few
/proc and /sys files).

One service can be served by more than one engine over time (Qwen: llama.cpp in qwen38-prod, vLLM in qwen38-vllm*).
Each engine has its own container name pattern and log parser; the engine of a request is the engine of the container
whose log it was read from.

Live load (Idle / Active / Busy) is a second, much lighter read every STATUS_INTERVAL seconds: `docker ps` and the log
lines of the last STATUS_WINDOW seconds of the one running Qwen container. It writes /www/status.json and nothing else;
it never touches the database rows or the pass above. No request is ever sent to a model.
"""
import base64, datetime as dt, fcntl, hashlib, json, os, re, sqlite3, subprocess, sys, threading, time
from pathlib import Path

DB_PATH = Path(os.environ.get("USAGE_DB", "/data/usage.db"))
WWW = Path(os.environ.get("USAGE_WWW", "/www"))
INTERVAL = int(os.environ.get("USAGE_INTERVAL", "300"))                   # seconds between passes in the day hours
INTERVAL_NIGHT = int(os.environ.get("USAGE_INTERVAL_NIGHT") or INTERVAL)  # ... and in the other hours; not set: the same
DAY_FROM, DAY_TO = (int(x) for x in (os.environ.get("USAGE_DAY_HOURS") or "8-20").split("-"))   # day hours in TZ; DAY_TO is not included
TZ = dt.timezone(dt.timedelta(hours=int(os.environ.get("USAGE_TZ_HOURS", "8"))))   # Taiwan, no DST
SSH_TARGET = os.environ.get("USAGE_SSH_TARGET", "")          # empty: read this host's Docker (staging only)
SSH_KEY = os.environ.get("USAGE_SSH_KEY", "/run/usage/id_key")
KNOWN_HOSTS = os.environ.get("USAGE_KNOWN_HOSTS", "/run/usage/known_hosts")
SOURCE_LABEL = os.environ.get("USAGE_SOURCE_LABEL") or (SSH_TARGET.split("@")[-1] if SSH_TARGET else "localhost")
BANNER = os.environ.get("USAGE_BANNER", "")
TAIL = int(os.environ.get("USAGE_TAIL", "20000"))            # cap per incremental read; a full window triggers a refetch
OVERLAP = dt.timedelta(seconds=5)                           # re-read a little; keys drop the duplicates
HW_REFRESH = int(os.environ.get("USAGE_HW_REFRESH", "86400"))   # seconds between hardware reads: hardware rarely changes.
#                                                                 0 = never ask the server, and the page shows no hardware section
HW_FIXTURE = os.environ.get("USAGE_HW_FIXTURE", "")             # staging and tests: a saved answer instead of a server
TEMPS = os.environ.get("USAGE_TEMPS", "1") != "0"                # 0 = never ask for temperatures, and the page shows none
TEMP_KEEP_DAYS, TEMP_SHOW_HOURS = 8, 24
TEMP_WARN = {"gpu": 85, "cpu": 90}                              # degrees C from which the page marks a reading as high
VLLM_STATS_S = float(os.environ.get("USAGE_VLLM_STATS_S", "10"))   # vLLM writes its throughput line every this many seconds
STATUS_INTERVAL = int(os.environ.get("USAGE_STATUS_INTERVAL", "30"))   # seconds between live load reads; 0 = none, and the page shows no load
STATUS_WINDOW = 60                                                    # the live read looks at the log lines of the last this many seconds
BUSY_TOKENS = int(os.environ.get("USAGE_BUSY_TOKENS", "150000"))      # context in use from which the server counts as busy
BUSY_SHARE = 0.97                                                     # ... or this share of the engine's context memory, if that is less
LOAD_KEEP_DAYS = 60
RESOURCES = os.environ.get("USAGE_RESOURCES", "1") != "0"             # 0 = the live read asks for no CPU, GPU, memory or disk figures
RES_KEEP_DAYS = 7                                                     # the page draws at most the last 24 hours of them
RES_LONG_STEP = 300                                                   # seconds per point of the 24-hour lines
DAILY_DAYS, WEEKLY_WEEKS = 60, 26
HERE = Path(__file__).parent
TEMPLATE, LOGO = HERE / "dashboard.html", HERE / "technexion-logo.svg"

# Which containers feed which service. Patterns also match renamed backups such as qwen38-prod-pre-mmproj,
# so history survives a redeploy as long as the old container still exists when the collector runs.
# A service is either one {"parser", "match"} or a list of "sources", one per engine: {"engine", "parser", "match"}.
# A source may also have "image": a pattern the container's image must contain. The first source that fits wins.
# On 2026-12-05 :8000 moved to Qwen4 35B-A3B on llama.cpp in a container that kept the name qwen38-vllm-034, so the
# name alone no longer tells the engine; the image does. Containers whose image is not known yet match by name only.
SERVICES = json.loads(os.environ.get("USAGE_SERVICES") or "null") or [
    {"id": "qwen", "label": "Qwen (27B, Qwen4 since 12-05)", "role": "Chat and vision", "port": 8000, "sources": [
        {"engine": "llama.cpp", "parser": "llama", "match": r"^qwen38-prod(-.+)?$"},
        {"engine": "Qwen4 llama.cpp", "parser": "llama", "match": r"^(qwen38-vllm|qwen4)(-.+)?$", "image": r"llama\.cpp"},
        {"engine": "vLLM", "parser": "vllm", "match": r"^qwen38-vllm(-.+)?$"}]},
    {"id": "tea", "label": "TEA-ASR-1.1", "role": "Speech recognition", "port": 8001, "parser": "nginx", "match": r"^tea-gateway(-.+)?$"},
    {"id": "breeze", "label": "Breeze-ASR-25", "role": "Speech recognition", "port": 8002, "parser": "nginx", "match": r"^asr-gateway(-.+)?$"},
]

LLAMA_PROMPT = re.compile(r"task (\d+) \| prompt eval time =\s*[\d.]+ ms /\s*(\d+) tokens")
LLAMA_EVAL = re.compile(r"task (\d+) \|\s+eval time =\s*[\d.]+ ms /\s*(\d+) tokens")
LLAMA_ERROR = re.compile(r"send_error")
NGINX = re.compile(r'"(?P<m>[A-Z]+) (?P<p>[^ ?"]+)[^"]* HTTP/[\d.]+" (?P<s>\d{3}) ')
ASR_PATH = "/v1/audio/transcriptions"
# vLLM: one uvicorn access line per HTTP request (same shape as NGINX above), and a throughput line every 10 s while busy.
VLLM_PATHS = {"/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/messages"}
VLLM_RATE = re.compile(r"Engine \d+: Avg prompt throughput: ([\d.]+) tokens/s, Avg generation throughput: ([\d.]+) tokens/s")
# The same vLLM line goes on with the load: requests running and waiting, and the share of the context memory in use.
VLLM_STATE = re.compile(r"Running: (\d+) reqs, Waiting: (\d+) reqs, GPU KV cache usage: ([\d.]+)%")
VLLM_CAP = re.compile(r"GPU KV cache size: ([\d,]+) tokens")          # once at start: the size of that memory
LLAMA_CAP = re.compile(r"n_slots = (\d+)")                            # once at start: how many requests llama.cpp runs at a time
LLAMA_SLOT = re.compile(r"slot\s+(\w+): id\s+(\d+) \| task (-?\d+) \|")
LOG_LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z ?(.*)$")   # `docker logs --timestamps`
CID = re.compile(r"^[0-9a-f]{64}$")


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=60)
    c.execute("PRAGMA journal_mode=WAL")   # readers (the test tools) never block the collector
    c.executescript("""
      CREATE TABLE IF NOT EXISTS events (key TEXT PRIMARY KEY, service TEXT, ts TEXT, status TEXT,
                                         tokens_in INTEGER, tokens_out INTEGER, cid TEXT);
      CREATE INDEX IF NOT EXISTS events_service_ts ON events(service, ts);
      CREATE TABLE IF NOT EXISTS sources (cid TEXT PRIMARY KEY, name TEXT, service TEXT, first_ts TEXT,
                                          last_ts TEXT, done INTEGER DEFAULT 0, lines INTEGER DEFAULT 0);
      CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
      CREATE TABLE IF NOT EXISTS tokens (key TEXT PRIMARY KEY, service TEXT, ts TEXT, tokens_in INTEGER,
                                         tokens_out INTEGER, cid TEXT);
      CREATE TABLE IF NOT EXISTS temps (ts INTEGER, id TEXT, label TEXT, v REAL, PRIMARY KEY (ts, id));
      CREATE TABLE IF NOT EXISTS load (key TEXT PRIMARY KEY, service TEXT, ts TEXT, running INTEGER, waiting INTEGER,
                                       kv REAL, cid TEXT);
      CREATE INDEX IF NOT EXISTS load_service_ts ON load(service, ts);""")
    if "image" not in [r[1] for r in c.execute("PRAGMA table_info(sources)")]:
        c.execute("ALTER TABLE sources ADD COLUMN image TEXT")   # 2.4: the image tells the engine when names do not
        c.commit()
    if not c.execute("SELECT 1 FROM meta WHERE k='load_v2'").fetchone():
        # Once, when this version first runs: read the vLLM logs again from the start, so the load of the hours already
        # counted and the size of the context memory are known. Every event has its key, so no request is counted twice.
        for cid, name, image in c.execute("SELECT cid, name, image FROM sources").fetchall():
            f = service_for(name, image)
            if f and f["parser"] == "vllm":
                c.execute("UPDATE sources SET last_ts=NULL, lines=0, done=0 WHERE cid=?", (cid,))
        c.execute("INSERT OR REPLACE INTO meta VALUES ('load_v2', '1')")
        c.commit()
    return c


def nginx_status(code):
    code = int(code)
    if 200 <= code < 300: return "ok"
    if code == 499: return "cancelled"
    if code in (401, 403): return "unauthorized"
    if code >= 500: return "error"
    return "other"


def sources_of(svc):
    """The engines of a service: [{"engine", "parser", "match"}]. The short form is one unnamed engine."""
    return svc.get("sources") or [{"engine": svc.get("engine", ""), "parser": svc["parser"], "match": svc["match"]}]


def tokens_shown(svc):
    return any(src["parser"] in ("llama", "vllm") for src in sources_of(svc))


def service_for(name, image=None):
    """The service a container feeds, with the parser and engine of the source that matched its name (and image).
    A source with an "image" pattern is skipped while the image is not known."""
    for s in SERVICES:
        for src in sources_of(s):
            if re.match(src["match"], name or "") and (not src.get("image") or re.search(src["image"], image or "")):
                return {**s, "parser": src["parser"], "engine": src["engine"]}
    return None


def since_arg(last_ts):
    """RFC3339 time a little before the last stored line, for `docker logs --since`."""
    return (dt.datetime.fromisoformat(last_ts[:26]) - OVERLAP).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Reader:
    """Turns one container's log lines into events."""

    def __init__(self, c, svc, cid, since, tail):
        self.c, self.svc, self.cid, self.since, self.tail = c, svc, cid, since, tail
        self.tasks = {}          # llama task id -> event key, to attach the output token count
        self.added = self.lines = 0
        self.first = self.last = self.rc = None
        self.dup_ts, self.dup = None, {}

    @property
    def mode(self):
        return "full" if self.since is None else "incr" if self.tail else "refetch"

    def uniq(self, ts, key):
        """Docker can stamp identical lines with one timestamp; number them so each still gets its own key."""
        if ts != self.dup_ts: self.dup_ts, self.dup = ts, {}
        n = self.dup[key] = self.dup.get(key, -1) + 1
        return key if n == 0 else f"{key}:{n}"

    def add(self, key, ts, status, tokens_in=None):
        self.added += self.c.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,NULL,?)",
                                     (key, self.svc["id"], ts, status, tokens_in, self.cid)).rowcount

    def feed(self, ts, text):
        """ts is the Docker timestamp with nanoseconds. Keys are built from it, so re-reading a line changes nothing."""
        c, cid = self.c, self.cid[:12]
        self.lines += 1
        self.first = self.first or ts
        self.last = ts
        if self.svc["parser"] == "llama":
            if "n_slots" in text and (m := LLAMA_CAP.search(text)):
                c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"cap:{self.cid}", m[1]))
            if m := LLAMA_PROMPT.search(text):
                key = self.tasks[m[1]] = self.uniq(ts, f"{cid}:t{m[1]}:{ts}")   # task ids restart with the server; ts keeps them apart
                self.add(key, ts, "ok", int(m[2]))
            elif m := LLAMA_EVAL.search(text):
                key = self.tasks.get(m[1])
                if key is None:   # the prompt line arrived in an earlier pass
                    lo = f"{cid}:t{m[1]}:"
                    r = c.execute("SELECT key FROM events WHERE key >= ? AND key < ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
                                  (lo, lo[:-1] + ";", ts)).fetchone()
                    key = r and r[0]
                if key:
                    c.execute("UPDATE events SET tokens_out=? WHERE key=?", (int(m[2]), key))
            elif LLAMA_ERROR.search(text):
                self.add(self.uniq(ts, f"{cid}:err:{ts}:{sha(text)}"), ts, "error")
        elif self.svc["parser"] == "vllm":
            if m := VLLM_RATE.search(text):
                # No token count per request in this log. The line gives tokens per second over the last VLLM_STATS_S
                # seconds; prompt tokens served from the prefix cache are not in it.
                tin, tout = round(float(m[1]) * VLLM_STATS_S), round(float(m[2]) * VLLM_STATS_S)
                if tin or tout:
                    c.execute("INSERT OR IGNORE INTO tokens VALUES (?,?,?,?,?,?)",
                              (f"{cid}:tok:{ts}", self.svc["id"], ts, tin, tout, self.cid))
                if (s := VLLM_STATE.search(text)) and (int(s[1]) or int(s[2]) or tin or tout):   # one row per line with work in it
                    c.execute("INSERT OR IGNORE INTO load VALUES (?,?,?,?,?,?,?)",
                              (f"{cid}:load:{ts}", self.svc["id"], ts, int(s[1]), int(s[2]), float(s[3]), self.cid))
            elif "KV cache size" in text and (m := VLLM_CAP.search(text)):
                c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"cap:{self.cid}", m[1].replace(",", "")))
            elif (m := NGINX.search(text)) and m["m"] == "POST" and re.sub("/+", "/", m["p"]).rstrip("/") in VLLM_PATHS:
                self.add(self.uniq(ts, f"{cid}:{ts}:{sha(text)}"), ts, nginx_status(m["s"]))
        else:
            m = NGINX.search(text)
            if m and m["m"] == "POST" and re.sub("/+", "/", m["p"]).rstrip("/") == ASR_PATH:
                self.add(self.uniq(ts, f"{cid}:{ts}:{sha(text)}"), ts, nginx_status(m["s"]))


def sha(text):
    return hashlib.sha1(text.encode()).hexdigest()[:10]


def remote_script(jobs):
    """Shell script for the source host: list containers, then print the requested log ranges between markers."""
    out = ["ps=$(docker ps -a --no-trunc --format '{{.ID}}|{{.Names}}|{{.State}}|{{.Image}}' </dev/null) || echo '@@PSFAIL'",
           "printf '%s\\n' \"$ps\" | sed 's/^/@@PS|/'"]
    for cid, since, tail in jobs:
        assert CID.match(cid) and (since is None or re.fullmatch(r"[\dT:.Z-]+", since)) and (tail is None or int(tail) > 0)
        opt = "--timestamps" + (f" --since {since}" if since else "") + (f" --tail {int(tail)}" if tail else "")
        out.append(f"echo '@@BEGIN|{cid}'; docker logs {opt} {cid} </dev/null 2>&1; rc=$?; echo; echo \"@@END|{cid}|$rc\"")
    if TEMPS: out.append(TEMP_SCRIPT)
    out.append("echo '@@DONE'")
    return "\n".join(out) + "\n"


# Fixed text, no interpolation; both commands only read. One line per GPU and one for the CPU sensor.
TEMP_SCRIPT = r"""nvidia-smi --query-gpu=index,temperature.gpu --format=csv,noheader,nounits </dev/null 2>/dev/null | sed 's/^/@@T|gpu|/'
for d in /sys/class/hwmon/hwmon*; do n=$(cat "$d/name" 2>/dev/null); case "$n" in k10temp|zenpower|coretemp) echo "@@T|cpu|$n|$(cat "$d/temp1_input" 2>/dev/null)";; esac; done"""


def parse_temps(lines):
    """[(id, label, degrees C)] from the @@T lines; anything unreadable is left out."""
    out, cpu = [], []
    for f in lines:
        try:
            if f[1] == "gpu":
                i, v = (x.strip() for x in f[2].split(","))
                if 0 < float(v) < 150: out.append((f"gpu{int(i)}", f"GPU {int(i)}", float(v)))
            elif f[1] == "cpu" and 0 < int(f[3]) < 150000:
                cpu.append(int(f[3]) / 1000)
        except (ValueError, IndexError):
            pass
    if cpu: out.append(("cpu", "CPU", round(max(cpu), 1)))
    return out


def store_temps(c, temps, now=None):
    if not temps: return
    now = int(now or time.time())
    c.executemany("INSERT OR REPLACE INTO temps VALUES (?,?,?,?)", [(now, i, label, v) for i, label, v in temps])
    c.execute("DELETE FROM temps WHERE ts < ?", (now - TEMP_KEEP_DAYS * 86400,))
    c.execute("DELETE FROM load WHERE ts < ?", (f"{dt.datetime.fromtimestamp(now - LOAD_KEEP_DAYS * 86400, dt.timezone.utc):%Y-%m-%dT%H:%M:%S}",))


def ssh_cmd():
    """The one way this program reaches the source host: a non-interactive shell that reads its script from stdin."""
    return ["ssh", "-F", "/dev/null", "-T", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3", "-o", "LogLevel=ERROR", SSH_TARGET, "sh -s"]


def stream(jobs, timeout=600):
    """Run the log script on the source host and yield its output lines. Raises if the command fails."""
    return run_script(remote_script(jobs), timeout)


def run_script(script, timeout):
    cmd = ssh_cmd() if SSH_TARGET else ["sh", "-s"]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    killer = threading.Timer(timeout, p.kill)
    killer.start()
    try:
        p.stdin.write(script.encode()); p.stdin.close()
        for raw in p.stdout:
            yield raw.decode("utf-8", "replace").rstrip("\r\n")
    finally:
        killer.cancel()
        p.stdout.close()
        if p.poll() is None: p.kill()
        p.wait()


def pull(c, jobs, svc_of, transport):
    """One round trip. Returns (containers, readers, temperature lines). Raises if the source did not answer completely."""
    ps, readers, cur, done, noise, temps = [], [], None, False, [], []
    spec = {cid: (since, tail) for cid, since, tail in jobs}
    for line in transport(jobs):
        if line.startswith("@@"):
            f = line.split("|")
            if f[0] == "@@PS" and len(f) in (4, 5) and CID.match(f[1]): ps.append((f[1], f[2], f[3], f[4] if len(f) == 5 else None))
            elif f[0] == "@@PSFAIL": raise RuntimeError("docker ps failed on the source host: " + " ".join(noise[-2:]))
            elif f[0] == "@@BEGIN" and f[1] in spec: cur = Reader(c, svc_of[f[1]], f[1], *spec[f[1]])
            elif f[0] == "@@END" and cur is not None:
                cur.rc = int(f[2]) if f[2].isdigit() else 1
                if cur.rc == 0:
                    c.execute("UPDATE sources SET last_ts=COALESCE(?, last_ts), lines=lines+?, "
                              "first_ts=CASE WHEN ? THEN COALESCE(?, first_ts) ELSE first_ts END WHERE cid=?",
                              (cur.last, cur.lines, cur.since is None, cur.first, cur.cid))
                c.commit()
                readers.append(cur); cur = None
            elif f[0] == "@@T": temps.append(f)
            elif f[0] == "@@DONE": done = True
        elif cur is not None:
            if m := LOG_LINE.match(line):
                cur.feed(f"{m[1]}.{(m[2] or ''):0<9}"[:29], m[3])
        elif line:
            noise.append(line[:200])
    c.commit()
    if not done:
        raise RuntimeError("no complete answer from the source host: " + (" / ".join(noise[-3:]) or "connection closed"))
    return ps, readers, temps


def collect(c, transport=stream):
    """Read what is new from every matching container. Returns the readers used, for logging."""
    rows = {r[0]: r for r in c.execute("SELECT cid, name, service, last_ts, done, image FROM sources")}
    svc_of = {cid: f for cid, r in rows.items() if (f := service_for(r[1], r[5])) and f["id"] == r[2]}
    jobs = [(cid, since_arg(r[3]) if r[3] else None, TAIL if r[3] else None)
            for cid, r in rows.items() if not r[4] and cid in svc_of]
    ps, readers, temps = pull(c, jobs, svc_of, transport)
    store_temps(c, parse_temps(temps))
    state = {cid: (name, st, image) for cid, name, st, image in ps}
    running = {f["id"]: f["engine"] for name, st, image in state.values() if st == "running" and (f := service_for(name, image))}
    c.execute("INSERT OR REPLACE INTO meta VALUES ('engine_now', ?)", (json.dumps(running),))

    more = [(r.cid, r.since, None) for r in readers if r.rc == 0 and r.tail and r.lines >= r.tail]   # window was full
    for cid, (name, st, image) in state.items():
        svc, row = service_for(name, image), rows.get(cid)
        if row is None and svc:                      # a container we have not seen: read its whole log once
            c.execute("INSERT INTO sources (cid, name, service, image) VALUES (?,?,?,?)", (cid, name, svc["id"], image))
            svc_of[cid] = svc
            more.append((cid, None, None))
        elif row is not None:
            if row[1] != name: c.execute("UPDATE sources SET name=? WHERE cid=?", (name, cid))
            if image and row[5] != image:
                c.execute("UPDATE sources SET image=? WHERE cid=?", (image, cid))
                old = svc_of.get(cid)
                if svc and svc["id"] == row[2] and (old is None or old["parser"] != svc["parser"]):
                    # it was read with the wrong parser (an engine change under the same name): read its whole log again.
                    # Every event has its key, so nothing already counted is counted twice.
                    c.execute("UPDATE sources SET last_ts=NULL, lines=0, first_ts=NULL, done=0 WHERE cid=?", (cid,))
                    svc_of[cid] = svc
                    more = [m for m in more if m[0] != cid] + [(cid, None, None)]
                    continue
                if svc and svc["id"] == row[2]: svc_of[cid] = svc
            if row[4] and st == "running" and cid in svc_of:   # a stopped container was started again
                more.append((cid, since_arg(row[3]) if row[3] else None, None))
    c.commit()
    if more:
        readers += pull(c, more, svc_of, transport)[1]

    ok = {r.cid for r in readers if r.rc == 0}
    for cid in set(rows) | set(svc_of):
        name, st, _ = state.get(cid, (None, None, None))
        if st is None: done = 1                              # container removed: nothing more to read
        elif st != "running" and cid in ok: done = 1         # stopped and read to the end
        elif st == "running": done = 0
        else: continue
        c.execute("UPDATE sources SET done=? WHERE cid=?", (done, cid))
    c.commit()
    return readers


# ---- Live load: Idle / Active / Busy. A light read of its own; it writes status.json and no database row. ----

PS_SCRIPT = ["ps=$(docker ps -a --no-trunc --format '{{.ID}}|{{.Names}}|{{.State}}|{{.Image}}' </dev/null) || echo '@@PSFAIL'",
             "printf '%s\\n' \"$ps\" | sed 's/^/@@PS|/'"]
LIVE_PARSERS = ("llama", "vllm")   # the engines whose log tells the load


def status_script(cids, res=False):
    """Shell script for the source host: list containers, then print the last STATUS_WINDOW seconds of the given logs.
    res: also print the resource counters (RES_SCRIPT)."""
    out = list(PS_SCRIPT)
    for cid in cids:
        assert CID.match(cid)
        out.append(f"echo '@@BEGIN|{cid}'; docker logs --since {int(STATUS_WINDOW)}s --tail 400 {cid} </dev/null 2>&1; echo; echo '@@END|{cid}'")
    if res: out.append(RES_SCRIPT)
    out.append("echo '@@DONE'")
    return "\n".join(out) + "\n"


# ---- Resources of the source host: CPU, GPU, memory and disk, read with the live load. Fixed text, no interpolation. ----
# Every command only reads: kernel counters under /proc and /sys, the free space of the root file system, and the graphics
# driver's query. The CPU and disk figures are counters since boot; the share of time comes from two reads in a row.
RES_SCRIPT = r"""echo "@@R|up|$(cut -d' ' -f1 /proc/uptime 2>/dev/null)"
grep '^cpu' /proc/stat 2>/dev/null | sed 's/^/@@R|stat|/'
grep -E '^(MemTotal|MemAvailable):' /proc/meminfo 2>/dev/null | sed 's/^/@@R|mem|/'
cut -d' ' -f1 /proc/loadavg 2>/dev/null | sed 's/^/@@R|loadavg|/'
df -B1 --output=source,size,used,avail / 2>/dev/null | tail -n 1 | sed 's/^/@@R|df|/'
grep -E ' (nvme[0-9]+n[0-9]+|sd[a-z]+|vd[a-z]+) ' /proc/diskstats 2>/dev/null | sed 's/^/@@R|disk|/'
nvidia-smi --query-gpu=index,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits </dev/null 2>/dev/null | sed 's/^/@@R|gpu|/'
for d in /sys/class/hwmon/hwmon*; do n=$(cat "$d/name" 2>/dev/null); case "$n" in k10temp|zenpower|coretemp) echo "@@R|ct|$(cat "$d/temp1_input" 2>/dev/null)";; esac; done"""
DISK_PART = re.compile(r"^/dev/(nvme\d+n\d+|mmcblk\d+)p\d+$|^/dev/([a-z]+)\d*$")


def parse_res(lines, prev=None):
    """(sample, counters) from the @@R lines. prev: the counters of the read before; without them, or after a restart of the
    host, the figures that need two reads (CPU and disk activity) are None. Anything unreadable is left out."""
    raw = {"up": None, "cpu": {}, "disk": {}}
    s = {"cpu": None, "cores": None, "load1": None, "cpu_temp": None, "mem": None, "gpus": [], "disk": None}
    root, temps = None, []
    num = lambda v: None if v.strip() in ("", "N/A", "[N/A]", "[Not Supported]") else float(v)
    for f in lines:
        try:
            kind, text = f[0], "|".join(f[1:])
            if kind == "up": raw["up"] = float(text)
            elif kind == "stat":
                w = text.split()
                v = [int(x) for x in w[1:9]]            # user nice system idle iowait irq softirq steal
                raw["cpu"][w[0]] = (sum(v) - v[3] - v[4], sum(v))
            elif kind == "mem":
                k, v = text.split(":"); raw[k] = int(v.split()[0]) * 1024
            elif kind == "loadavg": s["load1"] = float(text)
            elif kind == "df":
                w = text.split()
                root = {"dev": w[0], "total": int(w[1]), "used": int(w[2]), "free": int(w[3])}
            elif kind == "disk":
                w = text.split()
                raw["disk"][w[2]] = (int(w[5]), int(w[9]), int(w[12]))   # sectors read, sectors written, ms doing I/O
            elif kind == "gpu":
                w = text.split(",")
                g = {"i": int(w[0]), "util": num(w[1]), "vram_used": num(w[2]), "vram_total": num(w[3]), "temp": num(w[4]), "power": num(w[5])}
                if g["vram_used"] is not None and g["vram_total"]: g["vram_pct"] = round(g["vram_used"] / g["vram_total"] * 100, 1)
                s["gpus"].append(g)
            elif kind == "ct" and 0 < int(text) < 150000: temps.append(int(text) / 1000)
        except (ValueError, IndexError):
            pass
    if temps: s["cpu_temp"] = round(max(temps), 1)
    s["gpus"].sort(key=lambda g: g["i"])
    if raw.get("MemTotal") and raw.get("MemAvailable") is not None:
        used = raw["MemTotal"] - raw["MemAvailable"]
        s["mem"] = {"used": used, "total": raw["MemTotal"], "pct": round(used / raw["MemTotal"] * 100, 1)}
    span = raw["up"] - prev["up"] if prev and raw["up"] is not None and prev.get("up") is not None else None
    two = span is not None and 1 <= span <= 900          # a restart of the host, or a long gap: no shares for this read
    share = lambda a, b: None if not b or b[1] < a[1] or b[1] == a[1] else round(max(0.0, min(100.0, (b[0] - a[0]) / (b[1] - a[1]) * 100)), 1)
    if two and "cpu" in raw["cpu"] and "cpu" in prev["cpu"]:
        s["cpu"] = share(prev["cpu"]["cpu"], raw["cpu"]["cpu"])
        ids = sorted((k for k in raw["cpu"] if k != "cpu" and k in prev["cpu"]), key=lambda k: int(k[3:]))
        cores = [share(prev["cpu"][k], raw["cpu"][k]) for k in ids]
        if cores and all(v is not None for v in cores): s["cores"] = cores
    elif raw["cpu"]:
        s["n_cpu"] = len(raw["cpu"]) - ("cpu" in raw["cpu"])
    if s["cores"]: s["n_cpu"] = len(s["cores"])
    if root and root["total"] > 0:
        m = DISK_PART.match(root["dev"]); name = (m[1] or m[2]) if m else None
        d = {"dev": name, "used": root["used"], "total": root["total"], "free": root["free"],
             "pct": round(root["used"] / (root["used"] + root["free"]) * 100, 1) if root["used"] + root["free"] else None,   # as df shows it
             "busy": None, "read": None, "write": None}
        a, b = (prev["disk"].get(name) if two else None), raw["disk"].get(name)
        if a and b and all(y >= x for x, y in zip(a, b)):
            d["busy"] = round(max(0.0, min(100.0, (b[2] - a[2]) / (span * 1000) * 100)), 1)
            d["read"] = round((b[0] - a[0]) * 512 / span); d["write"] = round((b[1] - a[1]) * 512 / span)   # bytes per second
        s["disk"] = d
    seen = s["mem"] or s["gpus"] or s["disk"] or raw["cpu"]
    return (s if seen else None), raw


class Resources:
    """Keeps the counters of the last read, and the readings of the last days in a small database of its own, so the
    thread of the live read never waits for the counting pass."""

    def __init__(self, path=None):
        self.prev, self.path, self.c, self.mark = None, path, None, None

    def db(self):
        if self.c is None:
            path = self.path or DB_PATH.parent / "resources.db"
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.c = sqlite3.connect(path, timeout=10)
            self.c.execute("CREATE TABLE IF NOT EXISTS res (ts INTEGER PRIMARY KEY, j TEXT)")
        return self.c

    def __call__(self, lines, now):
        sample, self.prev = parse_res(lines, self.prev)
        if sample is None: return None
        up = self.prev.get("up")
        self.mark = {"boot": round(now - up) if up else None, "mem": sample["mem"] and sample["mem"]["total"],
                     "gpus": len(sample["gpus"]), "cpus": sample.get("n_cpu"), "disk": sample["disk"] and sample["disk"]["total"]}
        row = {"c": sample["cpu"], "m": sample["mem"] and sample["mem"]["pct"], "d": sample["disk"] and sample["disk"]["busy"],
               "g": [g["util"] for g in sample["gpus"]], "v": [g.get("vram_pct") for g in sample["gpus"]]}
        c = self.db()
        c.execute("INSERT OR REPLACE INTO res VALUES (?,?)", (int(now), json.dumps(row, separators=(",", ":"))))
        c.execute("DELETE FROM res WHERE ts < ?", (int(now) - RES_KEEP_DAYS * 86400,))
        c.commit()
        step = max(10, STATUS_INTERVAL or 30)
        return {"now": sample, "h1": self.series(now, step, 3600 // step), "h24": self.series(now, RES_LONG_STEP, 86400 // RES_LONG_STEP)}

    def series(self, now, step, n):
        """n points of `step` seconds ending now: the mean of the readings in each; None where there was no reading."""
        start, n_gpu = int(now) - n * step, 0
        rows = [(ts, json.loads(j)) for ts, j in self.db().execute("SELECT ts, j FROM res WHERE ts > ? AND ts <= ? ORDER BY ts", (start, int(now)))]
        for _, r in rows: n_gpu = max(n_gpu, len(r.get("g") or []))
        acc = {}
        for ts, r in rows:
            i = min(n - 1, (ts - start - 1) // step)
            vals = [("cpu", r.get("c")), ("mem", r.get("m")), ("disk", r.get("d"))]
            for k in range(n_gpu):
                vals.append((f"gpu{k}", (r.get("g") or [])[k] if k < len(r.get("g") or []) else None))
                vals.append((f"vram{k}", (r.get("v") or [])[k] if k < len(r.get("v") or []) else None))
            for name, v in vals:
                if v is not None:
                    a = acc.setdefault(name, {}).setdefault(i, [0.0, 0]); a[0] += v; a[1] += 1
        line = lambda name: [round(acc[name][i][0] / acc[name][i][1], 1) if name in acc and i in acc[name] else None for i in range(n)]
        return {"end": int(now), "step": step, "cpu": line("cpu"), "mem": line("mem"), "disk": line("disk"),
                "gpu": [line(f"gpu{k}") for k in range(n_gpu)], "vram": [line(f"vram{k}") for k in range(n_gpu)]}


def busy_from(cap):
    """Tokens of context in use from which the server counts as busy."""
    return min(BUSY_TOKENS, int(cap * BUSY_SHARE)) if cap else BUSY_TOKENS


def load_state(parser, lines, cap):
    """The load one engine's last log lines show. cap: vLLM = tokens of context memory, llama.cpp = slots; None = not known."""
    if parser == "vllm":
        run = wait = 0; kv = 0.0; work = False
        for text in lines:   # the last line wins. Short requests end between two lines: then only the throughput shows them
            if m := VLLM_STATE.search(text):
                run, wait, kv = int(m[1]), int(m[2]), float(m[3])
                r = VLLM_RATE.search(text); work = bool(r and (float(r[1]) or float(r[2])))
        used = round(kv / 100 * cap) if cap else None
        busy = wait > 0 or (used is not None and used >= busy_from(cap))
        return {"state": "busy" if busy else "active" if run or work else "idle", "running": run, "waiting": wait,
                "kv_pct": kv, "ctx_used": used, "ctx_total": cap or None, "busy_tokens": busy_from(cap) if cap else None}
    slots = {}
    for text in lines:
        if (m := LLAMA_SLOT.search(text)) and int(m[3]) >= 0: slots[m[2]] = m[1] != "release"
    run = sum(slots.values())
    return {"state": "busy" if cap and run >= cap else "active" if run else "idle", "running": run, "slots": cap or None}


STATUS_CIDS = {}   # service id -> the running container the next read asks for


def status_once(run=run_script, cap_of=lambda cid: None, now=None, resources=None):
    """One live read. Returns the content of status.json. Raises if the source did not answer completely.
    resources: a Resources object; then the read also asks for the CPU, GPU, memory and disk figures."""
    live = [s for s in SERVICES if any(src["parser"] in LIVE_PARSERS for src in sources_of(s))]
    for _ in range(2):   # a second round trip only when a container was started or replaced since the last read
        ps, logs, cur, done, res = [], {}, None, False, []
        for line in run(status_script(sorted(STATUS_CIDS.values()), resources is not None), 25):
            f = line.split("|")
            if f[0] == "@@PS" and len(f) in (4, 5) and CID.match(f[1]): ps.append((f[1], f[2], f[3], f[4] if len(f) == 5 else None))
            elif f[0] == "@@R" and len(f) >= 3 and cur is None: res.append(f[1:])
            elif f[0] == "@@PSFAIL": raise RuntimeError("docker ps failed on the source host")
            elif f[0] == "@@BEGIN" and len(f) == 2: cur = logs.setdefault(f[1], [])
            elif f[0] == "@@END": cur = None
            elif f[0] == "@@DONE": done = True
            elif cur is not None and line: cur.append(line)
        if not done: raise RuntimeError("no complete answer from the source host")
        found = {}
        for cid, name, st, image in ps:
            f = service_for(name, image)
            if st == "running" and f and f["parser"] in LIVE_PARSERS: found[f["id"]] = (cid, f)
        want = {sid: cid for sid, (cid, _) in found.items()}
        if want == STATUS_CIDS: break
        STATUS_CIDS.clear(); STATUS_CIDS.update(want)
    out = {}
    for s in live:
        if s["id"] in found and found[s["id"]][0] in logs:
            cid, f = found[s["id"]]
            out[s["id"]] = dict(load_state(f["parser"], logs[cid], cap_of(cid)), engine=f.get("engine"))
        else:
            out[s["id"]] = {"state": "offline"}
    data = {"epoch": int(now or time.time()), "interval_s": STATUS_INTERVAL, "window_s": STATUS_WINDOW, "services": out}
    if resources is not None:
        try: data["res"] = resources(res, data["epoch"])
        except Exception as e:   # the load state does not depend on these figures
            data["res"] = None; print(f"{dt.datetime.now(TZ):%F %T} resources: not stored: {str(e)[:160]}", flush=True)
    return data


def stored_cap(cid):
    """What the counting pass learned from the container's start lines: tokens of context memory, or slots."""
    try:
        c = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
        try: r = c.execute("SELECT v FROM meta WHERE k=?", (f"cap:{cid}",)).fetchone()
        finally: c.close()
        return int(r[0]) if r else None
    except (sqlite3.Error, ValueError):
        return None


def status_loop():
    ok = None
    resources = Resources() if RESOURCES else None
    while True:
        t = time.time()
        try:
            data = status_once(cap_of=stored_cap, resources=resources)
            mark = resources and resources.mark
            if mark and mark_changed(HW_LIVE.get("mark"), mark):   # a restart or other hardware: the counting pass reads it now
                HW_LIVE["mark"] = mark; HW_WAKE.set()
            WWW.mkdir(parents=True, exist_ok=True)
            publish("status.json", json.dumps(data, separators=(",", ":")))
            if ok is not True:
                print(f"{dt.datetime.now(TZ):%F %T} live load: reading every {STATUS_INTERVAL} s | "
                      + ", ".join(f"{k} {v['state']}" for k, v in data["services"].items()), flush=True)
            ok = True
        except Exception as e:   # the page sees an old status.json and says so
            if ok is not False: print(f"{dt.datetime.now(TZ):%F %T} live load: read FAILED: {str(e)[:200]}", flush=True)
            ok = False
        time.sleep(max(5, STATUS_INTERVAL - (time.time() - t)))


def load_today(c, now):
    """Per service: for each hour of today, the seconds with requests (in progress or just answered) and the seconds counted as busy."""
    start = dt.datetime.combine(now.date(), dt.time(), TZ).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    caps = {k[4:]: int(v) for k, v in c.execute("SELECT k, v FROM meta WHERE k LIKE 'cap:%'") if v.isdigit()}
    out = {}
    for sid, ts, run, wait, kv, cid in c.execute("SELECT service, ts, running, waiting, kv, cid FROM load WHERE ts >= ? ORDER BY ts", (start,)):
        t = local(ts)
        if t.date() != now.date(): continue
        cap = caps.get(cid)
        busy = wait > 0 or bool(cap and kv / 100 * cap >= busy_from(cap))
        h = out.setdefault(sid, [[0, 0] for _ in range(24)])[t.hour]
        h[1 if busy else 0] += VLLM_STATS_S
    return {sid: [[min(3600, round(a)), min(3600 - min(3600, round(a)), round(b))] for a, b in hours] for sid, hours in out.items()}


# ---- Hardware of the source host: read once a day, shown as a panel. Nothing here touches the request counts. ----

# Fixed text, no interpolation. Every command only reads; stdin is closed so none of them can swallow the script.
HW_SCRIPT = r"""LC_ALL=C; export LC_ALL
echo '@@HW|cpu'; lscpu </dev/null 2>/dev/null
echo '@@HW|mem'; grep -m1 '^MemTotal' /proc/meminfo 2>/dev/null
echo '@@HW|dmi'; udevadm info /sys/devices/virtual/dmi/id </dev/null 2>/dev/null | grep 'MEMORY_' | grep -v -e SERIAL -e ASSET_TAG
echo '@@HW|board'; echo "vendor=$(cat /sys/devices/virtual/dmi/id/sys_vendor 2>/dev/null)"; echo "board=$(cat /sys/devices/virtual/dmi/id/board_name 2>/dev/null)"
echo '@@HW|disk'; lsblk -d -b -n -P -o NAME,TYPE,ROTA,TRAN,SIZE,MODEL </dev/null 2>/dev/null
echo '@@HW|nvme'; for d in /sys/class/nvme/nvme*; do [ -r "$d/device/current_link_speed" ] && echo "${d##*/}|$(cat "$d/device/current_link_speed")|$(cat "$d/device/current_link_width")"; done
echo '@@HW|fs'; df -B1 --output=size,used / </dev/null 2>/dev/null | tail -n 1
echo '@@HW|gpu'; nvidia-smi --query-gpu=index,name,memory.total,clocks.max.graphics,clocks.max.memory,pcie.link.gen.max,pcie.link.width.current,power.limit,driver_version --format=csv,noheader,nounits </dev/null 2>/dev/null
echo '@@HW|os'; echo "name=$(. /etc/os-release 2>/dev/null; echo "$PRETTY_NAME")"; echo "kernel=$(uname -r)"
echo '@@HW|end'
"""

# The driver does not report the memory type. These come from NVIDIA's published specifications; other models show no type.
# For GDDR6 and GDDR6X the driver's "memory clock" is half the data rate per pin (10,501 MHz = 21 Gbps); only those get a rate.
VRAM_TYPE = {"RTX 5090": "GDDR7", "RTX 5080": "GDDR7", "RTX 4090": "GDDR6X", "RTX 4080": "GDDR6X", "RTX 3090": "GDDR6X"}
PCIE_GEN = {2.5: "1.0", 5.0: "2.0", 8.0: "3.0", 16.0: "4.0", 32.0: "5.0", 64.0: "6.0"}   # link speed in GT/s


def parse_hardware(text):
    """Turn the answer to HW_SCRIPT into display-ready tiles. Whatever the host did not report is left out."""
    sec, cur = {}, None
    for line in text.splitlines():
        if line.startswith("@@HW|"): cur = sec.setdefault(line[5:].strip(), [])
        elif cur is not None and line.strip(): cur.append(line.strip())
    kv = lambda name, sep: {a.strip(): b.strip() for a, _, b in (l.partition(sep) for l in sec.get(name, [])) if b.strip()}
    num = lambda s: float(s) if s and re.fullmatch(r"\d+(\.\d+)?", s.strip()) else None
    whole = lambda v: f"{v:,.0f}"
    items = {}
    tile = lambda key, label, value, details: items.__setitem__(
        key, {"id": key, "label": label, "value": value, "details": [d for d in details if d]})

    cpu = kv("cpu", ":")
    if cpu.get("Model name"):
        name = re.sub(r"\(R\)|\(TM\)|\s+CPU\b|\s+@.*$|\s+\d+-Core Processor$|\s+Processor$", "", cpu["Model name"])
        sockets = int(num(cpu.get("Socket(s)")) or 1)
        cores, threads = sockets * int(num(cpu.get("Core(s) per socket")) or 0), int(num(cpu.get("CPU(s)")) or 0)
        mhz = num(cpu.get("CPU max MHz"))
        tile("cpu", "CPU", (f"{sockets} × " if sockets > 1 else "") + " ".join(name.split()),
             [cores and f"{cores} cores" + (f" · {threads} threads" if threads else ""), mhz and f"Up to {mhz / 1000:.2f} GHz"])

    dimms = {}
    for l in sec.get("dmi", []):
        if m := re.match(r"(?:E:\s*)?MEMORY_DEVICE_(\d+)_([A-Z_]+)=(.*)$", l):
            dimms.setdefault(m[1], {})[m[2]] = m[3].strip()
    mods = [d for d in dimms.values() if (num(d.get("SIZE")) or 0) > 0]
    usable = re.search(r"(\d+)\s*kB", " ".join(sec.get("mem", [])))
    gib = lambda b: f"{b / 2**30:,.0f} GB"
    if mods:
        one = lambda field: {d.get(field) for d in mods} - {None, "", "Unknown"}
        types, sizes, run, rated = one("TYPE"), one("SIZE"), one("CONFIGURED_SPEED_MTS"), one("SPEED_MTS")
        maker = {" ".join(x for x in (d.get("MANUFACTURER"), d.get("PART_NUMBER")) if x) for d in mods} - {""}
        first = (f"{len(mods)} × {gib(num(mods[0]['SIZE']))} modules" if len(sizes) == 1 else f"{len(mods)} modules") \
            + (f" · {maker.pop()}" if len(maker) == 1 else "")
        speed = None
        if len(run) == 1:
            speed = f"Running at {next(iter(run))} MT/s" + (f" · rated for {next(iter(rated))} MT/s" if len(rated) == 1 and rated != run else "")
        elif len(rated) == 1:
            speed = f"Rated for {next(iter(rated))} MT/s"
        tile("mem", "Memory", gib(sum(num(d["SIZE"]) for d in mods)) + (f" {types.pop()}" if len(types) == 1 else ""), [first, speed])
    elif usable:
        tile("mem", "Memory", gib(int(usable[1]) * 1024), ["Usable, as the operating system reports it"])

    gpus = [f for f in ([x.strip() for x in l.split(",")] for l in sec.get("gpu", [])) if len(f) == 9 and f[0].isdigit()]
    driver = None
    if gpus:
        names = [g[1] for g in gpus]
        each = " each" if len(gpus) > 1 else ""
        uniq = lambda i, fmt: " / ".join(dict.fromkeys(fmt(num(g[i])) for g in gpus if num(g[i]) is not None))
        link = uniq(5, lambda v: f"PCIe {v:.0f}.0") + (f" ×{w}" if (w := uniq(6, lambda v: f"{v:.0f}")) else "")
        watts, driver = uniq(7, whole), gpus[0][8]
        def limit(i, what):   # the driver's upper limit, not a running speed: one figure when the cards agree, else one per card
            vals = [(g[0], num(g[i])) for g in gpus if num(g[i]) is not None]
            if len({v for _, v in vals}) == 1: return f"{what} limit: {whole(vals[0][1])} MHz"
            return f"{what} limit: " + " · ".join(f"{whole(v)}\u00a0MHz\u00a0(GPU\u00a0{n})" for n, v in vals) if vals else None   # a card's figure stays on one line
        tile("gpu", "GPU", " + ".join(f"{names.count(n)} × {n}" if names.count(n) > 1 else n for n in dict.fromkeys(names)),
             [limit(3, "Core clock"),
              " · ".join(x for x in (link.strip(), watts and f"power limit {watts} W{each if '/' not in watts else ''}") if x)])
        mem = [num(g[2]) for g in gpus if num(g[2]) is not None]   # MiB
        if mem:
            kinds = {next((t for k, t in VRAM_TYPE.items() if k in n), None) for n in names}
            kind, mclocks = (kinds.pop() if len(kinds) == 1 else None), {num(g[4]) for g in gpus} - {None}
            speed = limit(4, "Memory clock")
            if kind in ("GDDR6", "GDDR6X") and len(mclocks) == 1:
                rate = f"{2 * next(iter(mclocks)) / 1000:.1f}".rstrip("0").rstrip(".")
                speed = f"{rate} Gbps per pin · memory clock {whole(next(iter(mclocks)))} MHz"
            tile("vram", "VRAM", f"{sum(mem) / 1024:,.0f} GB" + (f" {kind}" if kind else ""),
                 [len(mem) > 1 and len(set(mem)) == 1 and f"{len(mem)} × {mem[0] / 1024:,.0f} GB",
                  speed])

    disks = [d for d in (dict(re.findall(r'(\w+)="([^"]*)"', l)) for l in sec.get("disk", []))
             if d.get("TYPE") == "disk" and (num(d.get("SIZE")) or 0) > 0]
    if disks:
        size = lambda b: f"{b / 1e12:.2f} TB" if b >= 1e12 else f"{b / 1e9:,.0f} GB"
        kinds = {"NVMe SSD" if d.get("TRAN") == "nvme" else "SSD" if d.get("ROTA") == "0" else "HDD" for d in disks}
        links = {f[0]: f for f in (l.split("|") for l in sec.get("nvme", [])) if len(f) == 3}
        pcie = {f"PCIe {PCIE_GEN[g]} ×{f[2].strip()}" for f in (links.get(re.sub(r"n\d+$", "", d.get("NAME", ""))) for d in disks)
                if f and (m := re.match(r"[\d.]+", f[1])) and (g := float(m[0])) in PCIE_GEN}
        fs = [num(x) for x in " ".join(sec.get("fs", [])).split()]
        used = f"{size(fs[1])} used of {size(fs[0])} usable ({fs[1] / fs[0]:.0%})" if len(fs) == 2 and all(fs) else None
        models = list(dict.fromkeys(" ".join(d.get("MODEL", "").split()) or d.get("NAME", "") for d in disks))
        tile("disk", "Storage", size(sum(num(d["SIZE"]) for d in disks)) + " " + (kinds.pop() if len(kinds) == 1 else "storage"),
             [" · ".join(x for x in ((f"{len(disks)} drives: " if len(disks) > 1 else "") + ", ".join(models),
                                     pcie.pop() if len(pcie) == 1 else None) if x), used])

    board, osv = kv("board", "="), kv("os", "=")
    name = " ".join(x for x in (board.get("vendor"), board.get("board")) if x)
    software = " · ".join(x for x in (osv.get("name"), osv.get("kernel") and "Linux " + osv["kernel"]) if x)
    if name or software:
        tile("sys", "Mainboard and OS" if name else "Operating system", name or software, [name and software, driver and f"NVIDIA driver {driver}"])
    return {"items": [items[k] for k in ("gpu", "vram", "cpu", "mem", "disk", "sys") if k in items]}


HW_LIVE = {}                  # "mark": what the last live read saw of the host (start time, memory, number of GPUs and threads, disk size)
HW_WAKE = threading.Event()   # set by the live read when that mark changed: the counting loop then runs a pass at once
BOOT_SLACK = 120              # seconds two start times may differ and still be the same start (clock and connection delays)


def mark_changed(old, new):
    """True when the host was restarted or shows other hardware than at `old`. A restart is the only time memory, CPU or
    cards can be exchanged, so it always asks for a new hardware read."""
    if not new: return False
    if not old: return True
    if old.get("boot") is None or new.get("boot") is None:
        if old.get("boot") != new.get("boot"): return True
    elif abs(old["boot"] - new["boot"]) > BOOT_SLACK: return True
    return any(old.get(k) != new.get(k) for k in ("mem", "gpus", "cpus", "disk"))


def hardware_text(timeout=40):
    """The raw answer to HW_SCRIPT, or None when there is no server to ask (the staging copy without a saved answer)."""
    if HW_FIXTURE:
        return Path(HW_FIXTURE).read_text(encoding="utf-8", errors="replace")
    if not SSH_TARGET:
        return None
    p = subprocess.run(ssh_cmd(), input=HW_SCRIPT.encode(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    text = p.stdout.decode("utf-8", "replace")
    if "@@HW|end" not in text:
        raise RuntimeError("no complete answer: " + (" / ".join(text.strip().splitlines()[-2:]) or "connection closed"))
    return text


def refresh_hardware(c, force=False):
    """Read the hardware when the last read is older than HW_REFRESH, or when the live read saw that the host was restarted
    or shows other hardware since then. Returns a log line, or None when nothing was due.
    It never raises: after an error the last good answer stays on the page and the next try is an hour later."""
    if HW_REFRESH <= 0:
        return "hardware: switched off (USAGE_HW_REFRESH=0), the server was not asked" if force else None
    live = HW_LIVE.get("mark")
    try:
        meta = dict(c.execute("SELECT k, v FROM meta WHERE k IN ('hw_next', 'hw_mark', 'hw_tried')"))
        waiting = "hw_next" in meta and time.time() < float(meta["hw_next"])
        load = lambda k: json.loads(meta[k]) if meta.get(k) else None
        changed = bool(live) and mark_changed(load("hw_mark"), live)
        if changed and waiting and meta.get("hw_tried") and not mark_changed(load("hw_tried"), live):
            changed = False   # this state was tried and the read failed: wait for the next try like any other failure
        if not force and not changed and waiting:
            return None
        text = hardware_text()
        if text is None:
            return None
        hw = parse_hardware(text)
        if not hw["items"]:
            raise RuntimeError("the answer held no hardware information")
        now = dt.datetime.now(TZ)
        hw.update(read=f"{now:%Y-%m-%d %H:%M}", read_epoch=int(now.timestamp()), sample=bool(HW_FIXTURE))
        c.execute("INSERT OR REPLACE INTO meta VALUES ('hw_json', ?)", (json.dumps(hw, ensure_ascii=False),))
        c.execute("INSERT OR REPLACE INTO meta VALUES ('hw_next', ?)", (str(int(time.time()) + HW_REFRESH),))
        c.execute("DELETE FROM meta WHERE k='hw_tried'")
        if live: c.execute("INSERT OR REPLACE INTO meta VALUES ('hw_mark', ?)", (json.dumps(live),))
        c.commit()
        return f"hardware: read ok, {len(hw['items'])} items" + (" (the server was restarted or its hardware changed)" if changed else "")
    except Exception as e:
        try:
            c.rollback()
            c.execute("INSERT OR REPLACE INTO meta VALUES ('hw_next', ?)", (str(int(time.time()) + min(HW_REFRESH, 3600)),))
            if live: c.execute("INSERT OR REPLACE INTO meta VALUES ('hw_tried', ?)", (json.dumps(live),))
            c.commit()
        except sqlite3.Error:
            pass
        return f"hardware: read FAILED, the last answer stays: {str(e)[:200]}"


def local(ts):
    return dt.datetime.fromisoformat(ts[:26]).replace(tzinfo=dt.timezone.utc).astimezone(TZ)


def interval_at(now=None):
    """Seconds from a pass at `now` to the next one: INTERVAL in the day hours, INTERVAL_NIGHT in the others."""
    hour = (now or dt.datetime.now(TZ)).astimezone(TZ).hour
    day = DAY_FROM <= hour < DAY_TO if DAY_FROM <= DAY_TO else hour >= DAY_FROM or hour < DAY_TO   # 22-6 wraps over midnight
    return INTERVAL if day else INTERVAL_NIGHT


def healthy(now=None):
    """Docker healthcheck: the page was rewritten recently, by the measure of the interval it was written under."""
    try: written = (WWW / "index.html").stat().st_mtime
    except OSError: return False
    return (now or time.time()) - written < 3 * interval_at(dt.datetime.fromtimestamp(written, TZ)) + 60


def build_data(c, now=None):
    now = now or dt.datetime.now(TZ); today = now.date()
    meta = dict(c.execute("SELECT k, v FROM meta"))
    since = {}
    for sid, first in c.execute("SELECT service, MIN(first_ts) FROM sources GROUP BY service"):
        if first: since[sid] = local(first).date()
    start = min(since.values(), default=today)
    day_keys = [start + dt.timedelta(d) for d in range((today - start).days + 1)][-DAILY_DAYS:]
    wk = lambda d: d - dt.timedelta(d.weekday())   # Monday
    week_keys = sorted({wk(start + dt.timedelta(d)) for d in range((today - start).days + 1)})[-WEEKLY_WEEKS:]

    blank = lambda: {"n": 0, "fail": {}, "tin": 0, "tout": 0}
    per, total, last_ts, last_hour, last_hour_by = {"day": {}, "week": {}}, {}, {}, {}, {}
    hour_ago = (now.astimezone(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%f")
    engines = {s["id"]: [src["engine"] for src in sources_of(s)] for s in SERVICES}
    split = {sid for sid, e in engines.items() if len(e) > 1}   # only these carry a per-engine breakdown ("eng")
    engine_memo = {}

    def engine_of(sid, name, image=None):   # the engine of the container the line was read from; unknown: the first engine
        if (name, image) not in engine_memo:
            f = service_for(name, image) if name else None
            engine_memo[name, image] = f["engine"] if f and f["id"] == sid else engines.get(sid, [""])[0]
        return engine_memo[name, image]

    def buckets(sid, ts, name, image=None):
        d = local(ts).date()
        for b in (per["day"].setdefault((sid, d), blank()), per["week"].setdefault((sid, wk(d)), blank()),
                  total.setdefault(sid, blank())):
            yield b
            if sid in split:
                yield b.setdefault("eng", {}).setdefault(engine_of(sid, name, image), blank())

    for sid, ts, status, tin, tout, name, image in c.execute(
            "SELECT e.service, e.ts, e.status, e.tokens_in, e.tokens_out, s.name, s.image FROM events e LEFT JOIN sources s ON s.cid = e.cid"):
        for bucket in buckets(sid, ts, name, image):
            if status == "ok":
                bucket["n"] += 1; bucket["tin"] += tin or 0; bucket["tout"] += tout or 0
            else:
                bucket["fail"][status] = bucket["fail"].get(status, 0) + 1
        if ts > last_ts.get(sid, ""): last_ts[sid] = ts
        if status == "ok" and ts >= hour_ago:
            last_hour[sid] = last_hour.get(sid, 0) + 1
            if sid in split:
                by = last_hour_by.setdefault(sid, {}); e = engine_of(sid, name, image); by[e] = by.get(e, 0) + 1
    for sid, ts, tin, tout, name, image in c.execute(   # engines that report tokens per time span, not per request
            "SELECT t.service, t.ts, t.tokens_in, t.tokens_out, s.name, s.image FROM tokens t LEFT JOIN sources s ON s.cid = t.cid"):
        for bucket in buckets(sid, ts, name, image):
            bucket["tin"] += tin or 0; bucket["tout"] += tout or 0
    loads = load_today(c, now)
    try: engine_now = json.loads(meta.get("engine_now") or "{}")
    except ValueError: engine_now = {}

    def series(gran, keys):
        out = {}
        for s in SERVICES:
            first = since.get(s["id"])
            first_k = None if first is None else (first if gran == "day" else wk(first))
            out[s["id"]] = [None if first_k is None or k < first_k else per[gran].get((s["id"], k), blank()) for k in keys]
        return out

    return {
        "generated": now.strftime("%Y-%m-%d %H:%M"), "generated_epoch": int(now.timestamp()),
        "today": today.isoformat(), "week": wk(today).isoformat(),
        "interval_s": interval_at(now),   # the interval in force now: the page expects the next pass after this long
        "intervals": None if INTERVAL == INTERVAL_NIGHT else
                     {"day_s": INTERVAL, "night_s": INTERVAL_NIGHT, "day_from": DAY_FROM, "day_to": DAY_TO},
        "banner": BANNER,
        "source": {"label": SOURCE_LABEL, "ok": meta.get("last_error") is None, "last_ok": meta.get("last_ok"),
                   "last_ok_epoch": int(meta["last_ok_epoch"]) if "last_ok_epoch" in meta else None},
        "services": [{"id": s["id"], "label": s["label"], "role": s.get("role", ""), "port": s["port"],
                      "kind": sources_of(s)[0]["parser"], "tokens": tokens_shown(s),
                      "engines": engines[s["id"]] if s["id"] in split else None,
                      "engine_now": engine_now.get(s["id"]) if s["id"] in split else None,
                      "last_hour_by": last_hour_by.get(s["id"], {}) if s["id"] in split else None,
                      "live": STATUS_INTERVAL > 0 and any(src["parser"] in LIVE_PARSERS for src in sources_of(s)),
                      # seconds per hour of today as [active, busy]; only engines that log their load (vLLM) have it
                      "load_today": (loads.get(s["id"]) or [[0, 0] for _ in range(24)])
                                    if any(src["parser"] == "vllm" for src in sources_of(s)) else None,
                      "since": since[s["id"]].isoformat() if s["id"] in since else None,
                      "total": total.get(s["id"], blank()), "last_hour": last_hour.get(s["id"], 0),
                      "last_request": local(last_ts[s["id"]]).strftime("%m/%d %H:%M") if s["id"] in last_ts else None}
                     for s in SERVICES],
        "day": {"keys": [k.isoformat() for k in day_keys], "data": series("day", day_keys)},
        "weekly": {"keys": [k.isoformat() for k in week_keys], "data": series("week", week_keys)},
        "hardware": json.loads(meta["hw_json"]) if HW_REFRESH > 0 and meta.get("hw_json") else None,
        "temps": temps_data(c, now),
        "status_s": STATUS_INTERVAL, "busy_tokens": BUSY_TOKENS, "hour_now": now.hour,
        "resources": RESOURCES and STATUS_INTERVAL > 0,
    }


def temps_data(c, now):
    """The last reading of every sensor and the readings of the last TEMP_SHOW_HOURS hours, or None."""
    if not TEMPS: return None
    end = int(now.timestamp())
    rows = c.execute("SELECT ts, id, label, v FROM temps WHERE ts > ? AND ts <= ? ORDER BY ts", (end - TEMP_SHOW_HOURS * 3600, end + 60)).fetchall()
    if not rows: return None
    last = rows[-1][0]
    hm = lambda t, f="%H:%M": dt.datetime.fromtimestamp(t, TZ).strftime(f)
    items = {}
    for ts, i, label, v in rows:
        items.setdefault(i, {"id": i, "label": label, "warn": TEMP_WARN.get(i.rstrip("0123456789")), "points": []})["points"].append([ts, v])
    out = []
    for i in sorted(items, key=lambda k: (not k.startswith("gpu"), k)):
        it, pts = items[i], items[i]["points"]
        if pts[-1][0] != last: continue   # a sensor that was not in the last reading
        hi = max(pts, key=lambda p: p[1])
        it.update(now=pts[-1][1], lo=min(p[1] for p in pts), hi=hi[1], hi_at=hm(hi[0], "%Y-%m-%d %H:%M"))
        out.append(it)
    return {"read": hm(last, "%Y-%m-%d %H:%M"), "read_epoch": last, "hours": TEMP_SHOW_HOURS, "items": out} if out else None


def publish(name, text):
    tmp = WWW / f".{name}.tmp"
    tmp.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    os.chmod(tmp, 0o644)
    os.replace(tmp, WWW / name)   # atomic: the web server never sees a half-written file


def render(c, now=None):
    data = build_data(c, now)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    logo = LOGO.read_bytes()
    html = (TEMPLATE.read_text(encoding="utf-8")
            .replace("__LOGO_DATA_URI__", "data:image/svg+xml;base64," + base64.b64encode(logo).decode())
            .replace("/*__DATA__*/null", payload.replace("</", "<\\/")))
    WWW.mkdir(parents=True, exist_ok=True)
    publish("technexion-logo.svg", logo)
    publish("data.json", payload)
    publish("index.html", html)
    return data


def run_once(force_hw=False):
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(DB_PATH.parent / "usage.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)   # one pass at a time: a manual --once waits for the scheduled pass
        return one_pass(force_hw)


def one_pass(force_hw=False):
    c = db()
    t = time.time(); stamp = f"{dt.datetime.now(TZ):%F %T}"
    reached = False
    try:
        readers = collect(c)
        c.execute("INSERT OR REPLACE INTO meta VALUES ('last_ok', ?)", (f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M}",))
        c.execute("INSERT OR REPLACE INTO meta VALUES ('last_ok_epoch', ?)", (str(int(time.time())),))
        c.execute("DELETE FROM meta WHERE k='last_error'")
        names = dict(c.execute("SELECT cid, name FROM sources"))
        detail = " | ".join(f"{names.get(r.cid, r.cid[:12])} {r.mode} {r.lines} lines" + ("" if r.rc == 0 else f" rc={r.rc}")
                            for r in readers) or "no sources yet"
        msg = f"pass ok: +{sum(r.added for r in readers)} events | {detail}"
        reached = True
    except Exception as e:   # keep the page up; it will say the data is stale
        c.rollback()
        c.execute("INSERT OR REPLACE INTO meta VALUES ('last_error', ?)", (str(e)[:300],))
        msg = f"pass FAILED: {e}"   # the detail stays in this log; the page only says the source is unreachable
    c.commit()
    hw = refresh_hardware(c, force_hw) if reached or force_hw else None   # after the counting is stored; it cannot change it
    wait = render(c)["interval_s"]
    total = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    print(f"{stamp} {msg} | total {total} events | {time.time() - t:.1f}s", flush=True)
    if hw: print(f"{stamp} {hw}", flush=True)
    c.close()
    return wait   # seconds to the next pass, the same number the page was given


if __name__ == "__main__":
    try: os.nice(10)
    except OSError: pass
    if "--healthy" in sys.argv:
        sys.exit(0 if healthy() else 1)
    if "--once" in sys.argv or "--hardware" in sys.argv:   # --hardware: one pass that also reads the hardware now
        run_once("--hardware" in sys.argv); sys.exit(0)
    if STATUS_INTERVAL > 0:
        threading.Thread(target=status_loop, daemon=True).start()
    last = None
    while True:
        wait = None
        try:
            wait = run_once()
        except Exception as e:   # keep the loop alive; the next pass retries
            print(f"{dt.datetime.now(TZ):%F %T} error: {e!r}", flush=True)
        wait = wait or interval_at()
        if wait != last:   # at the start, and each time the day hours begin or end
            rule = "" if INTERVAL == INTERVAL_NIGHT else \
                f" ({INTERVAL} s from {DAY_FROM:02d}:00 to {DAY_TO:02d}:00, {INTERVAL_NIGHT} s in the other hours)"
            print(f"{dt.datetime.now(TZ):%F %T} interval: next pass in {wait} s{rule}", flush=True)
            last = wait
        HW_WAKE.wait(wait); HW_WAKE.clear()   # earlier than planned only when the live read saw a restart or other hardware
