#!/usr/bin/env python3
"""Unit tests for usage.py with a fake source host. Needs no network and no Docker.

  docker run --rm --entrypoint python3 local/usage-dashboard:2.3 /app/test_usage.py -v
"""
import datetime as dt, json, os, re, sqlite3, tempfile, unittest
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ.update(USAGE_DB=f"{TMP}/unused.db", USAGE_WWW=f"{TMP}/www", USAGE_TAIL="50", USAGE_SERVICES="")
import usage  # noqa: E402

T0 = dt.datetime(2026, 11, 16, 2, 0, 0)   # Monday 10:00 in Taiwan
A, B, C, D = (ch * 64 for ch in "abcd")


def stamp(sec, ns=0):
    return f"{T0 + dt.timedelta(seconds=sec):%Y-%m-%dT%H:%M:%S}.{ns:09d}Z"


def llama(task, tin, tout=None, slot=1):
    lines = [f"0.01 I slot print_timing: id {slot:2d} | task {task} | prompt eval time = {7.5:10.2f} ms / {tin:5d} tokens ( 1.00 ms per token)"]
    if tout is not None:
        lines += [f"0.01 I slot print_timing: id {slot:2d} | task {task} |        eval time = {9.5:10.2f} ms / {tout:5d} tokens ( 1.00 ms per token)",
                  f"0.01 I slot print_timing: id {slot:2d} | task {task} |       total time = {17.0:10.2f} ms / {tin + tout:5d} tokens"]
    return lines


def access(status, method="POST", path="/v1/audio/transcriptions", size=26):
    return f'10.88.89.173 - - [19/Nov/2026:07:54:10 +0000] "{method} {path} HTTP/1.1" {status} {size} "-" "-"'


class FakeHost:
    """Answers the collector's script the way `docker ps` / `docker logs --timestamps --since --tail` would."""

    def __init__(self):
        self.containers, self.calls, self.fail = {}, [], False
        self.temps = []

    def add(self, cid, name, state="running", image=None):
        self.containers[cid] = {"name": name, "state": state, "lines": [], "image": image}

    def log(self, cid, sec, *texts, ns=None):
        for i, t in enumerate(texts):
            self.containers[cid]["lines"].append((stamp(sec, i if ns is None else ns), t))

    def __call__(self, jobs):
        self.calls.append(jobs)
        if self.fail:
            yield "ssh: connect to host 10.20.30.23 port 22: Connection timed out"
            return
        for cid, c in self.containers.items():
            yield f"@@PS|{cid}|{c['name']}|{c['state']}" + (f"|{c['image']}" if c.get("image") else "")
        for cid, since, tail in jobs:
            yield f"@@BEGIN|{cid}"
            if cid in self.containers:
                rows = [r for r in self.containers[cid]["lines"] if since is None or r[0][:26] >= since[:26]]   # --since is inclusive
                for ts, text in rows[-tail:] if tail else rows:
                    yield f"{ts} {text}"
                yield ""
                yield f"@@END|{cid}|0"
            else:
                yield f"Error response from daemon: No such container: {cid}"
                yield ""
                yield f"@@END|{cid}|1"
        for line in self.temps:
            yield line
        yield "@@DONE"


class Case(unittest.TestCase):
    def setUp(self):
        usage.DB_PATH = Path(tempfile.mkdtemp()) / "usage.db"
        self.c, self.h = usage.db(), FakeHost()
        self.h.add(A, "qwen38-prod"); self.h.add(B, "tea-gateway"); self.h.add(C, "asr-gateway")
        self.h.add("e" * 64, "ota-p6-integration-agent-gateway-1")   # must never be read

    def collect(self):
        return usage.collect(self.c, self.h)

    def counts(self, sid):
        return dict(self.c.execute("SELECT status, COUNT(*) FROM events WHERE service=? GROUP BY status", (sid,)))

    def tokens(self):
        return self.c.execute("SELECT COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0), "
                              "SUM(tokens_out IS NULL AND status='ok') FROM events WHERE service='qwen'").fetchone()

    def test_llama_requests_tokens_and_errors(self):
        self.h.log(A, 1, "0.01 I slot launch_slot_: id  1 | task 10 | processing task", *llama(10, 650, 3405))
        self.h.log(A, 2, *llama(11, 20, 5), "0.02 E srv    send_error: task id = 12, error: simulated failure")
        self.h.log(A, 3, *llama(13, 300, 40))
        self.collect()
        self.assertEqual(self.counts("qwen"), {"ok": 3, "error": 1})
        self.assertEqual(self.tokens(), (970, 3450, 0))

    def test_rereading_changes_nothing_and_later_passes_are_incremental(self):
        self.h.log(A, 1, *llama(10, 650, 3405)); self.h.log(B, 1, access(200), access(499)); self.h.log(C, 1, access(200))
        first = self.collect()
        self.assertEqual({r.mode for r in first}, {"full"})
        before = self.c.execute("SELECT * FROM events ORDER BY key").fetchall()
        for _ in range(3):
            again = self.collect()
            self.assertEqual({r.mode for r in again}, {"incr"})
            self.assertEqual(sum(r.added for r in again), 0)
        self.assertEqual(self.c.execute("SELECT * FROM events ORDER BY key").fetchall(), before)
        self.assertEqual(len(self.h.calls), 5)   # one extra call on the first pass only (new containers)
        self.assertNotIn("e" * 64, [j[0] for call in self.h.calls for j in call])

    def test_eval_line_that_arrives_in_a_later_pass_fills_the_tokens(self):
        self.h.log(A, 1, *llama(10, 650))                 # prompt line only: the answer is still being printed
        self.collect()
        self.assertEqual(self.tokens(), (650, 0, 1))
        self.h.log(A, 30, llama(10, 650, 3405)[1])        # well outside the 5 s overlap
        self.collect()
        self.assertEqual(self.tokens(), (650, 3405, 0))

    def test_task_ids_reused_after_a_server_restart_are_separate_requests(self):
        self.h.log(A, 1, *llama(0, 100, 10)); self.collect()
        self.h.log(A, 60, *llama(0, 200, 20)); self.collect()
        self.h.log(A, 120, llama(0, 300)[0]); self.collect()
        self.h.log(A, 180, llama(0, 300, 30)[1]); self.collect()
        self.assertEqual(self.counts("qwen"), {"ok": 3})
        self.assertEqual(self.tokens(), (600, 60, 0))

    def test_identical_gateway_lines_are_all_counted(self):
        self.h.log(B, 1, *[access(200)] * 40, ns=5)       # 40 identical lines, one timestamp
        self.h.log(B, 2, *[access(200)] * 40)             # 40 identical lines, different timestamps
        self.collect(); self.collect()
        self.assertEqual(self.counts("tea"), {"ok": 80})

    def test_gateway_status_classes_and_paths(self):
        self.h.log(C, 1, access(200), access(201), access(499), access(401), access(403), access(500), access(502),
                   access(404), access(429), access(200, path="/v1/audio/transcriptions?language=zh"),
                   access(200, path="//v1/audio/transcriptions/"),
                   access(404, path="/v1/audio/transcription"), access(200, method="GET", path="/v1/models"),
                   access(405, method="GET"), access(200, path="/v1/audio/speech"),
                   '2026/11/19 07:54:10 [error] 30#30: *9 connect() failed (111: Connection refused) while connecting to upstream, '
                   'client: 10.88.89.173, server: , request: "POST /v1/audio/transcriptions HTTP/1.1", upstream: "http://127.0.0.1:9000/"')
        self.collect()
        self.assertEqual(self.counts("breeze"), {"ok": 4, "cancelled": 1, "unauthorized": 2, "error": 2, "other": 2})
        self.assertEqual(self.counts("tea"), {})

    def test_a_full_tail_window_is_read_again_without_the_cap(self):
        self.h.log(B, 1, access(200)); self.collect()
        self.h.log(B, 20, *[access(200)] * 30)                                    # counted, then pushed out of the window
        self.h.log(B, 40, *[access(200, method="GET", path="/healthz")] * 200)    # more lines than USAGE_TAIL
        self.h.log(B, 60, *[access(500)] * 7)
        modes = [r.mode for r in self.collect() if r.cid == B]
        self.assertEqual(modes, ["incr", "refetch"])
        self.assertEqual(self.counts("tea"), {"ok": 31, "error": 7})

    def test_recreated_container_keeps_old_counts_and_reads_the_new_one(self):
        self.h.log(C, 1, *[access(200)] * 5); self.collect()
        del self.h.containers[C]; self.h.add(D, "asr-gateway"); self.h.log(D, 100, *[access(200)] * 3)
        self.collect(); self.collect()
        self.assertEqual(self.counts("breeze"), {"ok": 8})
        self.assertEqual(dict(self.c.execute("SELECT cid, done FROM sources WHERE service='breeze'")), {C: 1, D: 0})

    def test_stopped_container_is_read_once_then_left_alone(self):
        self.h.add(D, "qwen38-prod-pre-mmproj", state="exited"); self.h.log(D, -86400, *llama(5, 10, 1))
        self.collect(); self.collect()
        self.assertEqual(self.counts("qwen"), {"ok": 1})
        self.assertNotIn(D, [j[0] for j in self.h.calls[-1]])
        self.h.containers[D]["state"] = "running"; self.h.log(D, 200, *llama(6, 10, 1))   # started again
        self.collect()
        self.assertEqual(self.counts("qwen"), {"ok": 2})

    def test_failed_pull_raises_and_keeps_the_data(self):
        self.h.log(A, 1, *llama(10, 650, 3405)); self.collect()
        self.h.fail = True
        with self.assertRaises(RuntimeError):
            self.collect()
        self.assertEqual(self.counts("qwen"), {"ok": 1})

    def test_days_are_cut_in_taiwan_time_and_weeks_start_on_monday(self):
        sun, mon = dt.datetime(2026, 11, 15, 15, 59, 59), dt.datetime(2026, 11, 15, 16, 0, 0)   # UTC; +8 h is Sun 23:59:59 / Mon 00:00:00
        self.c.execute("INSERT INTO sources (cid, name, service, first_ts) VALUES (?,?,?,?)", (B, "tea-gateway", "tea", "2026-11-09T16:00:00.000000000"))
        for i, t in enumerate((sun, sun, mon)):
            ts = f"{t:%Y-%m-%dT%H:%M:%S}." + ("999999999" if t is sun else "000000000")
            self.c.execute("INSERT INTO events VALUES (?,?,?,?,NULL,NULL,?)", (f"k{i}", "tea", ts, "ok", B))
        d = usage.build_data(self.c, dt.datetime(2026, 11, 16, 9, 30, tzinfo=usage.TZ))
        day = dict(zip(d["day"]["keys"], d["day"]["data"]["tea"])); week = dict(zip(d["weekly"]["keys"], d["weekly"]["data"]["tea"]))
        self.assertEqual((day["2026-11-15"]["n"], day["2026-11-16"]["n"]), (2, 1))
        self.assertEqual((week["2026-11-09"]["n"], week["2026-11-16"]["n"]), (2, 1))
        self.assertEqual((d["today"], d["week"]), ("2026-11-16", "2026-11-16"))
        self.assertIsNone(d["day"]["data"]["qwen"][0])                      # no source yet: shown as "no record", not zero
        self.assertEqual(sum(b["n"] for b in d["day"]["data"]["tea"]), d["services"][1]["total"]["n"])

    # ---- interval: one number in the day hours, another in the other hours ----

    def schedule(self, day, night, hours):
        names = ("INTERVAL", "INTERVAL_NIGHT", "DAY_FROM", "DAY_TO")
        old = [getattr(usage, n) for n in names]
        self.addCleanup(lambda: [setattr(usage, n, v) for n, v in zip(names, old)])
        usage.INTERVAL, usage.INTERVAL_NIGHT, (usage.DAY_FROM, usage.DAY_TO) = day, night, hours

    def test_interval_is_longer_outside_the_day_hours(self):
        self.schedule(600, 900, (8, 20))
        at = lambda h, m=0, tz=usage.TZ: usage.interval_at(dt.datetime(2026, 11, 20, h, m, tzinfo=tz))
        self.assertEqual([at(7, 59), at(8), at(12), at(19, 59), at(20), at(0)], [900, 600, 600, 600, 900, 900])
        self.assertEqual(at(0, 30, dt.timezone.utc), 600)    # 08:30 in Taiwan: the hour is read in Taiwan time
        self.assertEqual(at(12, 30, dt.timezone.utc), 900)   # 20:30 in Taiwan
        self.schedule(600, 900, (22, 6))                     # day hours that wrap over midnight
        self.assertEqual([at(21), at(22), at(3), at(6)], [900, 600, 600, 900])
        self.schedule(600, 900, (0, 24))                     # the whole day is day
        self.assertEqual({at(h) for h in range(24)}, {600})

    def test_page_data_carries_the_interval_in_force_and_the_rule(self):
        self.schedule(600, 900, (8, 20))
        day, night = (dt.datetime(2026, 11, 20, h, 0, tzinfo=usage.TZ) for h in (10, 23))
        self.assertEqual(usage.build_data(self.c, day)["interval_s"], 600)
        self.assertEqual(usage.build_data(self.c, night)["interval_s"], 900)
        self.assertEqual(usage.build_data(self.c, night)["intervals"], {"day_s": 600, "night_s": 900, "day_from": 8, "day_to": 20})
        self.assertEqual(usage.render(self.c, night)["interval_s"], 900)   # the number the loop sleeps
        self.schedule(300, 300, (8, 20))
        self.assertIsNone(usage.build_data(self.c, night)["intervals"])    # one interval: the page says nothing about night

    def test_health_check_uses_the_interval_the_page_was_written_under(self):
        self.schedule(600, 900, (8, 20))
        usage.render(self.c)
        page = usage.WWW / "index.html"
        epoch = lambda h, m: dt.datetime(2026, 11, 20, h, m, tzinfo=usage.TZ).timestamp()
        os.utime(page, (epoch(7, 50), epoch(7, 50)))     # written at night: 3 x 900 + 60 s = 46 minutes allowed
        self.assertTrue(usage.healthy(epoch(8, 35)))
        self.assertFalse(usage.healthy(epoch(8, 37)))
        os.utime(page, (epoch(10, 0), epoch(10, 0)))     # written by day: 3 x 600 + 60 s = 31 minutes allowed
        self.assertTrue(usage.healthy(epoch(10, 30)))
        self.assertFalse(usage.healthy(epoch(10, 32)))
        old, usage.WWW = usage.WWW, Path(tempfile.mkdtemp())   # no page at all
        self.addCleanup(setattr, usage, "WWW", old)
        self.assertFalse(usage.healthy())

    def test_render_writes_the_page_and_matching_json(self):
        self.h.log(A, 1, *llama(10, 650, 3405)); self.collect()
        data = usage.render(self.c)
        www = Path(os.environ["USAGE_WWW"])
        html = (www / "index.html").read_text(encoding="utf-8")
        self.assertEqual(json.loads((www / "data.json").read_text(encoding="utf-8")), data)
        self.assertNotIn("__LOGO_DATA_URI__", html); self.assertNotIn("/*__DATA__*/null", html)
        self.assertIn('"generated_epoch"', html)
        self.assertEqual((www / "technexion-logo.svg").read_bytes(), usage.LOGO.read_bytes())
        for secret in ("id_key", "BEGIN OPENSSH", "llm@"):
            self.assertNotIn(secret, html)

    # ---- hardware panel: separate from the counting, and never able to disturb it ----

    SAMPLE = Path(usage.__file__).parent / "hw-sample.txt"   # the real answer of 10.20.30.23 to HW_SCRIPT, 2026-11-19

    def test_hardware_tiles_from_the_real_answer(self):
        text = self.SAMPLE.read_text(encoding="utf-8")
        got = {i["id"]: i for i in usage.parse_hardware(text)["items"]}
        self.assertEqual(list(got), ["gpu", "vram", "cpu", "mem", "disk", "sys"])
        self.assertEqual({k: v["value"] for k, v in got.items()}, {
            "gpu": "2 × NVIDIA GeForce RTX 4090", "vram": "48 GB GDDR6X", "cpu": "AMD Ryzen 7 9700X",
            "mem": "192 GB DDR5", "disk": "2.05 TB NVMe SSD", "sys": "ASUS ProArt B650-CREATOR"})
        self.assertEqual(got["gpu"]["details"], ["Core clock limit: 3,105\u00a0MHz\u00a0(GPU\u00a00) · 3,135\u00a0MHz\u00a0(GPU\u00a01)",   # no-break spaces inside a card's figure
                                                 "PCIe 4.0 ×8 · power limit 450 W each"])
        self.assertEqual(got["vram"]["details"], ["2 × 24 GB", "21 Gbps per pin · memory clock 10,501 MHz"])
        self.assertEqual(got["cpu"]["details"], ["8 cores · 16 threads", "Up to 5.58 GHz"])
        self.assertEqual(got["mem"]["details"], ["4 × 48 GB modules · Crucial Technology CP48G56C46U5.M16B1",
                                                 "Running at 3600 MT/s · rated for 5600 MT/s"])
        self.assertEqual(got["disk"]["details"][0], "KINGSTON SKC3000D2048G · PCIe 4.0 ×4")
        self.assertRegex(got["disk"]["details"][1], r"^\d\.\d\d TB used of 2\.01 TB usable \(\d+%\)$")
        self.assertEqual(got["sys"]["label"], "Mainboard and OS")
        self.assertEqual(got["sys"]["details"], ["Ubuntu 24.04.2 LTS · Linux 6.14.0-37-generic", "NVIDIA driver 575.51.03"])

    def test_hardware_query_only_reads_and_asks_for_no_serial_numbers(self):
        self.assertIn("grep -v -e SERIAL -e ASSET_TAG", usage.HW_SCRIPT)
        for word in ("SERIAL", "UUID", "ASSET_TAG"):
            self.assertNotIn(word, self.SAMPLE.read_text(encoding="utf-8").upper())
        code = "\n".join(l.split("; ", 1)[1] for l in usage.HW_SCRIPT.splitlines() if l.startswith("echo '@@HW|") and "; " in l)
        for word in ("sudo", "rm ", "mv ", "tee", "docker", "kill", "systemctl", "curl", "wget", ">>", "> /", "dmidecode"):
            self.assertNotIn(word, code)
        self.assertNotIn("{", usage.HW_SCRIPT.replace("${d##*/}", ""))     # fixed text: nothing is filled in at run time

    def test_hardware_answer_with_missing_parts_gives_fewer_tiles(self):
        self.assertEqual(usage.parse_hardware(""), {"items": []})
        self.assertEqual(usage.parse_hardware("ssh: connect to host 10.20.30.23 port 22: Connection timed out"), {"items": []})
        hw = usage.parse_hardware("@@HW|cpu\nModel name: Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz\nSocket(s): 2\n"
                                  "Core(s) per socket: 32\nCPU(s): 128\n@@HW|mem\nMemTotal:       65843088 kB\n@@HW|gpu\n@@HW|end\n")
        self.assertEqual([(i["id"], i["value"]) for i in hw["items"]], [("cpu", "2 × Intel Xeon Gold 6338"), ("mem", "63 GB")])
        other = usage.parse_hardware("@@HW|gpu\n0, NVIDIA RTX A6000, 49140, [N/A], [N/A], 4, 16, 300.00, 550.1\n@@HW|end\n")
        self.assertEqual([(i["id"], i["value"]) for i in other["items"]], [("gpu", "NVIDIA RTX A6000"), ("vram", "48 GB")])   # type not guessed
        self.assertEqual([i["details"] for i in other["items"]], [["PCIe 4.0 ×16 · power limit 300 W"], []])               # no clock reported: none shown
        same = usage.parse_hardware("@@HW|gpu\n0, NVIDIA GeForce RTX 3090, 24576, 2100, 9751, 4, 16, 350.00, 550.1\n"
                                    "1, NVIDIA GeForce RTX 3090, 24576, 2100, 9751, 4, 16, 350.00, 550.1\n@@HW|end\n")
        self.assertEqual(same["items"][0]["details"][0], "Core clock limit: 2,100 MHz")                # the cards agree: one figure
        self.assertEqual(same["items"][1]["details"], ["2 × 24 GB", "19.5 Gbps per pin · memory clock 9,751 MHz"])
        five = usage.parse_hardware("@@HW|gpu\n0, NVIDIA GeForce RTX 5090, 32607, 3090, 14001, 5, 16, 575.00, 570.1\n@@HW|end\n")
        self.assertEqual(five["items"][1]["details"], ["Memory clock limit: 14,001 MHz"])              # not GDDR6: no rate is derived

    def test_hardware_switched_off_asks_nothing_and_shows_nothing(self):
        now = dt.datetime(2026, 11, 16, 12, 0, tzinfo=usage.TZ)
        self.h.log(A, 1, *llama(10, 650, 3405)); self.collect()
        keep = usage.HW_REFRESH
        try:
            usage.HW_FIXTURE = str(self.SAMPLE)
            usage.refresh_hardware(self.c, force=True)
            self.assertEqual(len(usage.build_data(self.c, now)["hardware"]["items"]), 6)
            usage.HW_REFRESH, usage.HW_FIXTURE = 0, f"{TMP}/no-such-file.txt"     # a read would fail loudly; none may happen
            self.assertIsNone(usage.refresh_hardware(self.c))
            self.assertIn("switched off", usage.refresh_hardware(self.c, force=True))
            self.assertIsNone(usage.build_data(self.c, now)["hardware"])          # the stored answer is not shown either
            self.assertEqual(self.counts("qwen"), {"ok": 1})
        finally:
            usage.HW_REFRESH, usage.HW_FIXTURE = keep, ""

    def test_hardware_read_never_changes_the_counts_and_a_failure_keeps_the_last_answer(self):
        now = dt.datetime(2026, 11, 16, 12, 0, tzinfo=usage.TZ)
        self.h.log(A, 1, *llama(10, 650, 3405)); self.h.log(B, 2, access(200), access(499)); self.collect()
        before = usage.build_data(self.c, now)
        self.assertIsNone(before["hardware"])
        self.assertIsNone(usage.refresh_hardware(self.c))                  # no server and no saved answer: nothing to do
        try:
            usage.HW_FIXTURE = f"{TMP}/no-such-file.txt"
            self.assertIn("FAILED", usage.refresh_hardware(self.c))
            self.assertIsNone(usage.refresh_hardware(self.c))              # the next try waits; passes in between do not ask
            self.assertEqual(usage.build_data(self.c, now), before)
            usage.HW_FIXTURE = str(self.SAMPLE)
            self.assertEqual(usage.refresh_hardware(self.c, force=True), "hardware: read ok, 6 items")
            self.assertIsNone(usage.refresh_hardware(self.c))              # read once, then not again until HW_REFRESH has passed
            after = usage.build_data(self.c, now)
            self.assertEqual((len(after["hardware"]["items"]), after["hardware"]["sample"]), (6, True))
            self.assertEqual({k: v for k, v in after.items() if k != "hardware"}, {k: v for k, v in before.items() if k != "hardware"})
            usage.HW_FIXTURE = f"{TMP}/no-such-file.txt"
            self.assertIn("FAILED", usage.refresh_hardware(self.c, force=True))
            self.assertEqual(usage.build_data(self.c, now)["hardware"], after["hardware"])
            self.assertEqual(self.counts("qwen"), {"ok": 1}); self.assertEqual(self.counts("tea"), {"ok": 1, "cancelled": 1})
        finally:
            usage.HW_FIXTURE = ""

    def test_page_text_is_english_only(self):
        self.h.log(A, 1, *llama(10, 650, 3405)); self.collect()
        usage.HW_FIXTURE = str(self.SAMPLE)
        try:
            usage.refresh_hardware(self.c, force=True)
        finally:
            usage.HW_FIXTURE = ""
        usage.render(self.c)
        www = Path(os.environ["USAGE_WWW"])
        for name in ("index.html", "data.json"):
            text = (www / name).read_text(encoding="utf-8")
            found = sorted({ch for ch in text if "\u2e80" <= ch <= "\u9fff" or "\uff00" <= ch <= "\uffef"})
            self.assertEqual(found, [], name)

    # ---- one service on two engines: llama.cpp in qwen38-prod, vLLM in qwen38-vllm* ----

    V = "f" * 64
    VLLM_OK = 'INFO:     172.17.0.1:%d - "POST /v1/chat/completions HTTP/1.1" 200 OK'                      # real lines of
    VLLM_RATE = ("(APIServer pid=1) INFO 11-22 01:42:03 [loggers.py:320] Engine 000: Avg prompt throughput: %s tokens/s, "   # 2026-11-22
                 "Avg generation throughput: %s tokens/s, Running: 0 reqs, Waiting: 0 reqs, GPU KV cache usage: 0.0%%, Prefix cache hit rate: 0.0%%")

    def vllm_counts(self):
        return self.c.execute("SELECT COUNT(*), COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0) FROM tokens").fetchone()

    def test_vllm_requests_are_counted_from_the_access_lines(self):
        self.h.add(self.V, "qwen38-vllm-eval")
        self.h.log(self.V, 1, self.VLLM_OK % 50988, self.VLLM_OK % 50968, self.VLLM_OK % 50968,
                   'INFO:     10.20.30.149:46836 - "GET /props HTTP/1.1" 404 Not Found',
                   'INFO:     172.17.0.1:41000 - "GET /health HTTP/1.1" 200 OK',
                   'INFO:     172.17.0.1:41000 - "GET /metrics HTTP/1.1" 200 OK',
                   'INFO:     172.17.0.1:41000 - "GET /v1/models HTTP/1.1" 200 OK',
                   'INFO:     172.17.0.1:41002 - "POST /v1/chat/completions HTTP/1.1" 400 Bad Request',
                   'INFO:     172.17.0.1:41003 - "POST /v1/completions HTTP/1.1" 500 Internal Server Error',
                   'INFO:     172.17.0.1:41004 - "POST /v1/chat/completions HTTP/1.1" 401 Unauthorized',
                   'INFO:     172.17.0.1:41005 - "POST /tokenize HTTP/1.1" 200 OK')
        self.collect(); self.collect()   # a second read adds nothing
        self.assertEqual(self.counts("qwen"), {"ok": 3, "other": 1, "error": 1, "unauthorized": 1})

    def test_vllm_tokens_come_from_the_throughput_lines(self):
        self.h.add(self.V, "qwen38-vllm-eval")
        self.h.log(self.V, 3, self.VLLM_RATE % ("1036.8", "7.9")); self.h.log(self.V, 13, self.VLLM_RATE % ("0.0", "0.0"))
        self.h.log(self.V, 23, self.VLLM_RATE % ("20.7", "105.5"),
                   "(APIServer pid=1) INFO 11-22 02:08:23 [metrics.py:120] SpecDecoding metrics: Mean acceptance length: 2.19, Accepted: 578 tokens, Drafted: 1452 tokens")
        self.collect(); self.collect()
        self.assertEqual(self.vllm_counts(), (2, 10368 + 207, 79 + 1055))   # the idle line stores nothing
        self.assertEqual(self.counts("qwen"), {})                           # tokens never count as requests

    def test_two_engines_are_one_service_with_a_breakdown(self):
        self.h.log(A, 1, *llama(10, 650, 3405), *llama(11, 20, 5))
        self.h.containers[A]["state"] = "exited"
        self.h.add(self.V, "qwen38-vllm-eval")
        self.h.log(self.V, 60, self.VLLM_OK % 1, self.VLLM_OK % 2, self.VLLM_OK % 3,
                   'INFO:     172.17.0.1:9 - "POST /v1/chat/completions HTTP/1.1" 500 Internal Server Error',
                   self.VLLM_RATE % ("100.0", "50.0"))
        self.collect()
        d = usage.build_data(self.c, dt.datetime(2026, 11, 16, 10, 30, tzinfo=usage.TZ))
        q = d["services"][0]
        self.assertEqual((q["engines"], q["engine_now"], q["tokens"], q["kind"]), (["llama.cpp", "Qwen4 llama.cpp", "vLLM"], "vLLM", True, "llama"))
        self.assertEqual(q["last_hour_by"], {"llama.cpp": 2, "vLLM": 3}); self.assertEqual(q["last_hour"], 5)
        b = d["day"]["data"]["qwen"][-1]
        self.assertEqual((b["n"], b["fail"], b["tin"], b["tout"]), (5, {"error": 1}, 670 + 1000, 3410 + 500))
        self.assertEqual(b["eng"]["llama.cpp"], {"n": 2, "fail": {}, "tin": 670, "tout": 3410})
        self.assertEqual(b["eng"]["vLLM"], {"n": 3, "fail": {"error": 1}, "tin": 1000, "tout": 500})
        self.assertEqual(d["weekly"]["data"]["qwen"][-1]["eng"]["vLLM"]["n"], 3); self.assertEqual(q["total"]["eng"]["vLLM"]["n"], 3)
        t = d["services"][1]   # a service with one engine carries no breakdown
        self.assertEqual((t["engines"], t["engine_now"], t["tokens"]), (None, None, False))
        # back to llama.cpp: the vLLM container is removed, its numbers stay, the engine shown follows the running container
        del self.h.containers[self.V]; self.h.containers[A]["state"] = "running"; self.h.log(A, 120, *llama(12, 7, 3))
        self.collect()
        d = usage.build_data(self.c, dt.datetime(2026, 11, 16, 10, 30, tzinfo=usage.TZ))
        self.assertEqual(d["services"][0]["engine_now"], "llama.cpp")
        self.assertEqual((d["day"]["data"]["qwen"][-1]["n"], d["day"]["data"]["qwen"][-1]["eng"]["vLLM"]["n"]), (6, 3))

    LLAMA_IMG, VLLM_IMG = "ghcr.io/ggml-org/llama.cpp@sha256:" + "a" * 64, "vllm/vllm-openai:v0.34.0"
    Q4 = "1" * 64

    def test_llama_cpp_under_the_vllm_name_is_told_apart_by_its_image(self):
        # 2026-12-05: the 27B (vLLM) was renamed qwen38-vllm-034-27b and Qwen4 on llama.cpp took the name qwen38-vllm-034
        self.h.add(self.V, "qwen38-vllm-034-27b", state="exited", image=self.VLLM_IMG); self.h.log(self.V, 1, self.VLLM_OK % 1)
        self.h.add(self.Q4, "qwen38-vllm-034", image=self.LLAMA_IMG); self.h.log(self.Q4, 60, *llama(0, 120, 30), *llama(1, 80, 20))
        self.collect(); self.collect()
        self.assertEqual(self.counts("qwen"), {"ok": 3})
        d = usage.build_data(self.c, dt.datetime(2026, 11, 16, 10, 30, tzinfo=usage.TZ)); q = d["services"][0]
        self.assertEqual(q["engine_now"], "Qwen4 llama.cpp")
        self.assertEqual(q["total"]["eng"]["Qwen4 llama.cpp"], {"n": 2, "fail": {}, "tin": 200, "tout": 50})
        self.assertEqual(q["total"]["eng"]["vLLM"]["n"], 1)

    def test_a_container_read_with_the_wrong_parser_is_read_again_once(self):
        self.h.add(self.Q4, "qwen38-vllm-034"); self.h.log(self.Q4, 1, *llama(0, 120, 30))   # the version before: no image
        self.collect(); self.assertEqual(self.counts("qwen"), {})                            # read as vLLM: nothing found
        self.h.containers[self.Q4]["image"] = self.LLAMA_IMG; self.h.log(self.Q4, 60, *llama(1, 80, 20))
        self.collect(); self.assertEqual(self.counts("qwen"), {"ok": 2}); self.assertEqual(self.tokens(), (200, 50, 0))
        n = len(self.h.calls); self.collect(); self.collect()
        self.assertEqual(self.counts("qwen"), {"ok": 2}); self.assertEqual(len(self.h.calls), n + 2)   # no further re-reads
        self.assertEqual(self.c.execute("SELECT image FROM sources WHERE cid=?", (self.Q4,)).fetchone()[0], self.LLAMA_IMG)

    def test_an_old_database_gets_the_image_column(self):
        self.c.close(); c = sqlite3.connect(usage.DB_PATH); c.execute("ALTER TABLE sources DROP COLUMN image"); c.commit(); c.close()
        self.c = usage.db(); self.assertIn("image", [r[1] for r in self.c.execute("PRAGMA table_info(sources)")])

    def test_the_old_one_source_form_of_a_service_still_works(self):
        old, usage.SERVICES = usage.SERVICES, [{"id": "qwen", "label": "Q", "port": 8000, "parser": "llama", "match": r"^qwen38-prod(-.+)?$"}]
        self.addCleanup(setattr, usage, "SERVICES", old)
        self.h.log(A, 1, *llama(10, 650, 3405)); self.collect()
        d = usage.build_data(self.c, dt.datetime(2026, 11, 16, 10, 30, tzinfo=usage.TZ))
        self.assertEqual(self.counts("qwen"), {"ok": 1}); self.assertNotIn("eng", d["day"]["data"]["qwen"][-1])
        self.assertEqual((d["services"][0]["engines"], d["services"][0]["tokens"]), (None, True))

    # ---- temperatures: one read-only reading in every pass ----

    def test_temperatures_are_stored_and_shown(self):
        self.h.temps = ["@@T|gpu|0, 45", "@@T|gpu|1, 71", "@@T|cpu|k10temp|43750", "@@T|gpu|[N/A]", "@@T|cpu|coretemp|"]
        self.collect()
        self.assertEqual(self.c.execute("SELECT id, label, v FROM temps ORDER BY id").fetchall(),
                         [("cpu", "CPU", 43.8), ("gpu0", "GPU 0", 45.0), ("gpu1", "GPU 1", 71.0)])
        t = usage.build_data(self.c)["temps"]
        self.assertEqual([(i["id"], i["now"], i["lo"], i["hi"], i["warn"]) for i in t["items"]],
                         [("gpu0", 45.0, 45.0, 45.0, 85), ("gpu1", 71.0, 71.0, 71.0, 85), ("cpu", 43.8, 43.8, 43.8, 90)])
        self.assertEqual(len(t["items"][0]["points"]), 1)
        usage.store_temps(self.c, [("gpu0", "GPU 0", 60.0)], now=1)   # an old reading is dropped by the next one
        usage.store_temps(self.c, [("gpu0", "GPU 0", 50.0)])
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM temps WHERE ts = 1").fetchone()[0], 0)

    # ---- Live load: Idle / Active / Busy ----
    LOADLINE = ("(APIServer pid=1) INFO 11-22 06:21:03 [loggers.py:320] Engine 000: Avg prompt throughput: 4.6 tokens/s, "   # real line of 2026-11-22
                "Avg generation throughput: 2.7 tokens/s, Running: %d reqs, Waiting: %d reqs, GPU KV cache usage: %s%%, Prefix cache hit rate: 0.0%%")
    CAPLINE = "(EngineCore pid=131) INFO 11-22 06:05:11 [kv_cache_utils.py:2464] GPU KV cache size: 205,970 tokens, Maximum concurrency for 65,536 tokens per request: 3.14x"
    SLOTS = "srv    load_model: initializing, n_slots = 4, n_ctx_slot = 65536, kv_unified = 'false'"

    def test_vllm_state_comes_from_the_last_load_line(self):
        cap, st = 205970, lambda *rows: usage.load_state("vllm", [self.LOADLINE % r for r in rows], 205970)
        self.assertEqual(usage.load_state("vllm", [], cap)["state"], "idle")            # no line in the window: nothing is running
        self.assertEqual(st((2, 0, "40.0"), (0, 0, "0.0"))["state"], "active")          # nothing running now, but tokens in the last 10 s
        zero = self.VLLM_RATE % ("0.0", "0.0")
        self.assertEqual(usage.load_state("vllm", [self.LOADLINE % (2, 0, "40.0"), zero], cap)["state"], "idle")   # the last line wins
        a = st((3, 0, "68.9"))
        self.assertEqual((a["state"], a["running"], a["waiting"], a["ctx_used"], a["ctx_total"]), ("active", 3, 0, 141913, cap))
        self.assertEqual(st((3, 0, "72.5"))["state"], "active")                         # 149,328 tokens: just under
        self.assertEqual(st((3, 0, "73.0"))["state"], "busy")                           # 150,358 tokens
        self.assertEqual(st((8, 1, "20.0"))["state"], "busy")                           # a request is waiting
        self.assertEqual(a["busy_tokens"], 150000)                                      # 150,000, or 97% of the memory if that is less
        unknown = usage.load_state("vllm", [self.LOADLINE % (3, 0, "99.0")], None)      # size not read yet: only waiting can say busy
        self.assertEqual((unknown["state"], unknown["ctx_used"]), ("active", None))

    def test_llama_state_comes_from_the_slot_lines(self):
        go = lambda i, t: f"slot launch_slot_: id {i:2d} | task {t} | processing task, is_child = 0"
        end = lambda i, t: f"slot      release: id {i:2d} | task {t} | stop processing: n_tokens = 386, truncated = 0"
        lines = [go(0, 1), "slot print_timing: id  0 | task 1 | n_gen = 109, tg = 35.96 t/s", go(1, 2), end(0, 1),
                 "slot get_availabl: id  0 | task -1 | selected slot by LRU, t_last = 1"]
        self.assertEqual(usage.load_state("llama", lines, 4), {"state": "active", "running": 1, "slots": 4})
        self.assertEqual(usage.load_state("llama", lines + [end(1, 2)], 4)["state"], "idle")
        self.assertEqual(usage.load_state("llama", [go(i, i) for i in range(4)], 4)["state"], "busy")   # every slot in use
        self.assertEqual(usage.load_state("llama", ["slot print_timing: id  2 | task 9 | n_gen = 5"], 4)["running"], 1)   # started before the window

    def live(self, lines, state="running", name="qwen38-vllm", fail=False, image=None):
        """A source host for status_once: one Qwen container with these last log lines."""
        self.scripts = []
        def run(script, timeout):
            self.scripts.append(script)
            if fail: yield "ssh: connect to host 10.20.30.23 port 22: Connection timed out"; return
            yield f"@@PS|{self.V}|{name}|{state}" + (f"|{image}" if image else ""); yield f"@@PS|{B}|tea-gateway|running"
            for cid in re.findall(r"@@BEGIN\|(\w+)", script):
                yield f"@@BEGIN|{cid}"; yield from lines; yield ""; yield f"@@END|{cid}"
            yield "@@DONE"
        usage.STATUS_CIDS.clear()
        return run

    def test_live_read_reports_each_state_and_reads_only_the_running_qwen(self):
        got = usage.status_once(self.live([self.LOADLINE % (4, 0, "97.5")]), cap_of=lambda cid: 205970, now=1000)
        self.assertEqual(got["services"]["qwen"]["state"], "busy"); self.assertEqual(got["services"]["qwen"]["engine"], "vLLM")
        self.assertEqual((got["epoch"], sorted(got["services"])), (1000, ["qwen"]))     # the speech services have no load reading
        self.assertEqual(len(self.scripts), 2)                                          # first read: learn the container, then ask for its log
        self.assertNotIn(B, self.scripts[1]); self.assertIn(self.V, self.scripts[1])
        usage.status_once(lambda s, t: self.live_again(s, t), cap_of=lambda cid: None)  # afterwards one round trip per read
        self.assertEqual(usage.status_once(self.live([], state="exited"))["services"]["qwen"], {"state": "offline"})
        self.assertEqual(usage.status_once(self.live([self.SLOTS], name="qwen38-prod"), cap_of=lambda cid: 4)["services"]["qwen"],
                         {"state": "idle", "running": 0, "slots": 4, "engine": "llama.cpp"})
        with self.assertRaises(RuntimeError): usage.status_once(self.live([], fail=True))
        busy = [f"slot launch_slot_: id  {i} | task {i} | processing task" for i in range(8)]
        got = usage.status_once(self.live(busy, name="qwen38-vllm-034", image="ghcr.io/ggml-org/llama.cpp@sha256:ab"), cap_of=lambda cid: 8)
        self.assertEqual(got["services"]["qwen"], {"state": "busy", "running": 8, "slots": 8, "engine": "Qwen4 llama.cpp"})

    def live_again(self, script, timeout):
        self.assertIn(f"@@BEGIN|{self.V}", script); self.again = getattr(self, "again", 0) + 1
        yield f"@@PS|{self.V}|qwen38-vllm|running"; yield f"@@BEGIN|{self.V}"; yield f"@@END|{self.V}"; yield "@@DONE"

    def test_live_read_script_only_reads(self):
        script = usage.status_script([A, self.V])
        for word in ("sudo", "rm ", "mv ", "tee", "kill", "systemctl", "curl", "wget", ">>", "> /", "docker exec", "docker stop", "docker restart", "nvidia-smi"):
            self.assertNotIn(word, script)
        self.assertEqual(sorted({l.split("docker ")[1].split()[0] for l in script.splitlines() if "docker " in l}), ["logs", "ps"])
        self.assertIn("--since 60s --tail 400", script)
        with self.assertRaises(AssertionError): usage.status_script(["x; reboot"])

    # ---- resources: CPU, GPU, memory and SSD, read with the live load ----

    def res_lines(self, up, busy, total, sect=(1000, 2000, 500), gpu=("3, 22476, 24564, 41, 14.60", "97, 22476, 24564, 62, 244.3")):
        """What RES_SCRIPT prints on a host with 2 threads and 2 GPUs. busy/total: jiffies of the whole CPU since boot."""
        idle = total - busy
        out = [f"@@R|up|{up}", f"@@R|stat|cpu  {busy} 0 0 {idle} 0 0 0 0 0 0",
               f"@@R|stat|cpu0 {busy} 0 0 {total // 2 - busy} 0 0 0 0 0 0", f"@@R|stat|cpu1 0 0 0 {total // 2} 0 0 0 0 0 0",
               "@@R|mem|MemTotal:       200000000 kB", "@@R|mem|MemAvailable:   150000000 kB", "@@R|loadavg|1.25",
               "@@R|df|/dev/nvme0n1p2 2014002094080 1017820147712 893801193472",
               f"@@R|disk| 259       0 nvme0n1 5 0 {sect[0]} 9 7 0 {sect[1]} 9 0 {sect[2]} 9 0", "@@R|disk| 259       2 nvme0n1p2 5 0 1 9 7 0 1 9 0 1 9 0",
               "@@R|ct|48875"]
        return out + [f"@@R|gpu|{i}, {g}" for i, g in enumerate(gpu)]

    def fields(self, lines):
        return [l.split("|")[1:] for l in lines]

    def test_resources_need_two_reads_for_cpu_and_disk_activity(self):
        first, raw = usage.parse_res(self.fields(self.res_lines(1000.0, 1000, 20000)))
        self.assertEqual((first["cpu"], first["cores"], first["disk"]["busy"], first["n_cpu"]), (None, None, None, 2))
        self.assertEqual(first["mem"], {"used": 50000000 * 1024, "total": 200000000 * 1024, "pct": 25.0})
        self.assertEqual((first["disk"]["dev"], first["disk"]["pct"], first["cpu_temp"], first["load1"]), ("nvme0n1", 53.2, 48.9, 1.25))
        self.assertEqual([(g["i"], g["util"], g["vram_pct"], g["temp"], g["power"]) for g in first["gpus"]], [(0, 3.0, 91.5, 41.0, 14.6), (1, 97.0, 91.5, 62.0, 244.3)])
        # 30 s later: 3000 jiffies passed on the whole CPU, 1500 of them busy, all on thread 0; the drive worked 6 of the 30 s
        s, raw2 = usage.parse_res(self.fields(self.res_lines(1030.0, 2500, 23000, sect=(1000 + 60000, 2000 + 30000, 500 + 6000))), raw)
        self.assertEqual((s["cpu"], s["cores"]), (50.0, [100.0, 0.0]))
        self.assertEqual((s["disk"]["busy"], s["disk"]["read"], s["disk"]["write"]), (20.0, 60000 * 512 // 30, 30000 * 512 // 30))
        # after a restart of the host the counters start again: no share for that read, and no negative number
        s, _ = usage.parse_res(self.fields(self.res_lines(12.0, 10, 200, sect=(1, 1, 1))), raw2)
        self.assertEqual((s["cpu"], s["disk"]["busy"]), (None, None))

    def test_hardware_is_read_again_after_a_restart_or_a_hardware_change(self):
        m = {"boot": 1795000000, "mem": 192 * 2**30, "gpus": 2, "cpus": 16, "disk": 2 * 10**12}
        self.assertFalse(usage.mark_changed(m, dict(m, boot=m["boot"] + 5)))                    # the same start, read a little later
        self.assertFalse(usage.mark_changed(m, None))                                          # no live read: nothing to compare
        self.assertTrue(usage.mark_changed(None, m))
        for other in (dict(m, boot=m["boot"] + 3600), dict(m, mem=96 * 2**30), dict(m, gpus=1), dict(m, cpus=8), dict(m, disk=10**12)):
            self.assertTrue(usage.mark_changed(m, other), other)
        r = usage.Resources(Path(tempfile.mkdtemp()) / "resources.db")
        r(self.fields(self.res_lines(1000.0, 1000, 20000)), 1795001000)
        self.assertEqual((r.mark["boot"], r.mark["mem"], r.mark["gpus"], r.mark["cpus"]), (1795000000, 200000000 * 1024, 2, 2))
        old = (usage.HW_FIXTURE, usage.SSH_TARGET, dict(usage.HW_LIVE))
        try:
            usage.HW_FIXTURE, usage.SSH_TARGET = str(self.SAMPLE), ""
            usage.HW_LIVE.clear(); usage.HW_LIVE["mark"] = m
            self.assertIn("read ok", usage.refresh_hardware(self.c))                           # first read; the state of the host is kept
            self.assertIsNone(usage.refresh_hardware(self.c))                                  # nothing changed: once a day
            usage.HW_LIVE["mark"] = dict(m, boot=m["boot"] + 40)
            self.assertIsNone(usage.refresh_hardware(self.c))
            usage.HW_LIVE["mark"] = half = dict(m, boot=m["boot"] + 7200, mem=96 * 2**30)       # restarted with half the memory
            self.assertIn("restarted or its hardware changed", usage.refresh_hardware(self.c))
            self.assertIsNone(usage.refresh_hardware(self.c))
            usage.HW_LIVE["mark"] = dict(half, boot=half["boot"] + 9000)                       # restarted again, the read fails
            usage.HW_FIXTURE = str(Path(tempfile.mkdtemp()) / "missing.txt")
            self.assertIn("FAILED", usage.refresh_hardware(self.c))
            self.assertIsNone(usage.refresh_hardware(self.c))                                  # no new try on every pass
            usage.HW_FIXTURE = str(self.SAMPLE)
            self.c.execute("UPDATE meta SET v='0' WHERE k='hw_next'"); self.c.commit()         # the waiting time is over
            self.assertIn("restarted or its hardware changed", usage.refresh_hardware(self.c))
        finally:
            usage.HW_FIXTURE, usage.SSH_TARGET = old[0], old[1]
            usage.HW_LIVE.clear(); usage.HW_LIVE.update(old[2])

    def test_resources_with_missing_parts(self):
        self.assertEqual(usage.parse_res([])[0], None)                                         # an old host script: nothing to show
        s, _ = usage.parse_res(self.fields(["@@R|mem|MemTotal: 1000 kB", "@@R|mem|MemAvailable: 400 kB", "@@R|gpu|0, [N/A], [N/A], 24564, 41, [N/A]", "@@R|gpu|x", "@@R|df|garbage"]))
        self.assertEqual((s["mem"]["pct"], s["disk"], s["gpus"][0]["util"], len(s["gpus"])), (60.0, None, None, 1))

    def test_live_read_carries_the_resources_and_their_history(self):
        usage.STATUS_CIDS.clear()
        feed = {"lines": self.res_lines(1000.0, 1000, 20000)}
        def run(script, timeout):
            self.assertIn(usage.RES_SCRIPT, script)
            yield f"@@PS|{self.V}|qwen38-vllm|running"
            for cid in re.findall(r"@@BEGIN\|(\w+)", script):
                yield f"@@BEGIN|{cid}"; yield "a log line that says @@R|stat|cpu 9 9 9 9 9 9 9 9"; yield self.LOADLINE % (1, 0, "5.0"); yield ""; yield f"@@END|{cid}"
            yield from feed["lines"]; yield "@@DONE"
        r = usage.Resources(Path(tempfile.mkdtemp()) / "resources.db")
        t = 1795400000
        got = usage.status_once(run, now=t, resources=r)
        self.assertEqual(got["services"]["qwen"]["state"], "active")
        self.assertEqual((got["res"]["now"]["cpu"], got["res"]["now"]["mem"]["pct"]), (None, 25.0))
        feed["lines"] = self.res_lines(1030.0, 2500, 23000)
        got = usage.status_once(run, now=t + 30, resources=r)["res"]
        self.assertEqual((got["now"]["cpu"], got["now"]["cores"]), (50.0, [100.0, 0.0]))
        h1, h24 = got["h1"], got["h24"]
        self.assertEqual((h1["step"], len(h1["cpu"]), h1["end"], h24["step"], len(h24["cpu"])), (usage.STATUS_INTERVAL, 3600 // usage.STATUS_INTERVAL, t + 30, 300, 288))
        self.assertEqual((h1["cpu"][-2:], h1["mem"][-2:], h1["gpu"][1][-2:], h1["vram"][0][-1]), ([None, 50.0], [25.0, 25.0], [97.0, 97.0], 91.5))
        self.assertEqual((h1["cpu"][:-1].count(None), h24["mem"][-1], h24["cpu"][-1]), (len(h1["cpu"]) - 1, 25.0, 50.0))
        feed["lines"] = self.res_lines(1060.0, 2500, 26000)
        usage.status_once(run, now=t + 8 * 86400, resources=r)                               # old rows are dropped
        self.assertEqual(r.db().execute("SELECT COUNT(*) FROM res").fetchone()[0], 1)
        self.assertNotIn("res", usage.status_once(self.live([self.LOADLINE % (1, 0, "5.0")])))   # switched off: nothing asked, nothing shown

    def test_resource_script_only_reads(self):
        script = usage.status_script([self.V], res=True)
        self.assertIn(usage.RES_SCRIPT, script)
        for word in ("sudo", "rm ", "mv ", "tee", "kill", "systemctl", "curl", "wget", ">>", "> /", "docker exec", "docker stop", "docker restart", "dmidecode", "smartctl"):
            self.assertNotIn(word, script)
        self.assertEqual(sorted({l.split("docker ")[1].split()[0] for l in script.splitlines() if "docker " in l}), ["logs", "ps"])
        self.assertEqual(re.findall(r"nvidia-smi (\S+)", script), ["--query-gpu=index,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw"])
        self.assertTrue(usage.build_data(self.c)["resources"])

    def test_load_lines_are_stored_once_and_today_is_cut_by_hour(self):
        self.h.add(self.V, "qwen38-vllm")
        base = 0   # T0 is 10:00 in Taiwan
        self.h.log(self.V, base, self.CAPLINE)
        for i in range(6): self.h.log(self.V, base + 60 + 10 * i, self.LOADLINE % (2, 0, "30.0"))       # one minute active
        for i in range(3): self.h.log(self.V, base + 3600 + 10 * i, self.LOADLINE % (4, 0, "98.0"))     # next hour: 30 s busy by context
        self.h.log(self.V, base + 3700, self.LOADLINE % (8, 2, "10.0")); self.h.log(self.V, base + 3710, self.VLLM_RATE % ("0.0", "0.0"))   # 10 s busy by waiting; idle stores nothing
        self.collect(); self.collect()
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM load").fetchone()[0], 10)
        self.assertEqual(self.c.execute("SELECT v FROM meta WHERE k=?", (f"cap:{self.V}",)).fetchone()[0], "205970")
        now = T0.replace(tzinfo=dt.timezone.utc).astimezone(usage.TZ) + dt.timedelta(hours=3)
        d = usage.build_data(self.c, now); q = next(s for s in d["services"] if s["id"] == "qwen")
        h = 10
        self.assertEqual((q["load_today"][h], q["load_today"][h + 1]), ([60, 0], [0, 40]))
        self.assertTrue(q["live"]); self.assertEqual((d["status_s"], d["busy_tokens"]), (usage.STATUS_INTERVAL, 150000))
        self.assertIsNone(next(s for s in d["services"] if s["id"] == "tea")["load_today"]); self.assertFalse(next(s for s in d["services"] if s["id"] == "tea")["live"])

    def test_first_run_of_this_version_reads_the_vllm_logs_again_once(self):
        self.h.add(self.V, "qwen38-vllm"); self.h.log(self.V, 5, self.LOADLINE % (1, 0, "5.0")); self.h.log(self.V, 900, self.VLLM_OK % 1); self.collect()
        self.c.execute("DELETE FROM load"); self.c.execute("DELETE FROM meta WHERE k='load_v2'"); self.c.commit(); self.c.close()
        self.c = usage.db(); self.collect()                       # as if the rows had been counted by the version before
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM load").fetchone()[0], 1)
        self.assertEqual(self.counts("qwen"), {"ok": 1})           # and no request is counted twice
        self.c.execute("DELETE FROM load"); self.c.commit(); self.c.close(); self.c = usage.db(); self.collect()
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM load").fetchone()[0], 0)   # only once

    def test_no_temperature_answer_means_no_section_and_no_error(self):
        self.h.log(A, 1, *llama(10, 650, 3405)); self.collect()
        self.assertIsNone(usage.build_data(self.c)["temps"]); self.assertEqual(self.counts("qwen"), {"ok": 1})

    def test_the_script_sent_to_the_server_only_reads(self):
        script = usage.remote_script([(A, None, None)])
        self.assertIn(usage.TEMP_SCRIPT, script)
        for word in ("sudo", "rm ", "mv ", "tee", "kill", "systemctl", "curl", "wget", ">>", "> /", "docker exec", "docker stop", "docker restart"):
            self.assertNotIn(word, script)
        self.assertEqual(sorted(set(w for w in script.split() if w.startswith("docker"))), ["docker"])
        self.assertEqual(sorted({l.split("docker ")[1].split()[0] for l in script.splitlines() if "docker " in l}), ["logs", "ps"])
        old, usage.TEMPS = usage.TEMPS, False
        self.addCleanup(setattr, usage, "TEMPS", old)
        self.assertNotIn("nvidia-smi", usage.remote_script([]))


if __name__ == "__main__":
    unittest.main()
