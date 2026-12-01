#!/usr/bin/env python3
"""10-minute load test for the dashboard's busy state. Phases: idle, active, busy by context, busy by waiting, idle."""
import json, threading, time, urllib.request
BASE, MODEL = "http://10.20.30.23:8000", "Qwen3.8-27B-FP8"
OFF = {"chat_template_kwargs": {"enable_thinking": False}}
cnt = {"ok": 0, "err": 0, "out": 0}; lk = threading.Lock(); T0 = time.time()
def log(*a): print(time.strftime("%H:%M:%S"), "+%3ds" % (time.time() - T0), *a, flush=True)
def chat(content, max_tokens, timeout=600):
    body = dict(OFF, model=MODEL, max_tokens=max_tokens, temperature=0.7, messages=[{"role": "user", "content": content}])
    req = urllib.request.Request(BASE + "/v1/chat/completions", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        u = json.loads(urllib.request.urlopen(req, timeout=timeout).read())["usage"]
        with lk: cnt["ok"] += 1; cnt["out"] += u["completion_tokens"]
        return u
    except Exception as e:
        with lk: cnt["err"] += 1
        log("error", repr(e)[:150]); time.sleep(2)
def loops(n, until, fn):
    def run(i):
        k = 0
        while time.time() < until: fn(i, k); k += 1
    th = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    [t.start() for t in th]; [t.join() for t in th]
def long_text(i, lines):
    return "".join("[%d] 第 %d 段：測試站 %d 在批號 L%05d 記錄的電壓是 %d.%d V，溫度 %d 度。\n" % (i, j, (j + i) % 17, j * 7 + i, 3 + j % 3, j % 10, 20 + j % 40) for j in range(1, lines + 1))
TOPICS = ["嵌入式 Linux 開機流程", "SD 卡燒錄後的驗證", "產線測試資料的追溯", "CPU 上的語音辨識速度", "eMMC 和 SD 卡的差別", "量化對語言模型的影響"]
ASK = "\n請用繁體中文寫一篇約一千字的說明，談這份記錄可以怎麼分析。"

log("phase idle-1 (120 s, no requests)"); time.sleep(120)
log("phase active (180 s, 3 parallel)")
loops(3, T0 + 300, lambda i, k: chat("請用繁體中文寫約四百字說明：" + TOPICS[(i + k) % 6], 500))
log("phase busy-context: calibrate")
u = chat("A" + long_text(9, 1000) + ASK, 1)
per = (u["prompt_tokens"] - 60) / 1000; lines = int(50300 / per)
log("1000 lines = %d tokens; using %d lines per prompt" % (u["prompt_tokens"], lines))
P = [long_text(i, lines) + ASK for i in range(4)]
def ctx(i, k):
    u = chat(P[i], 1000)
    if u and k == 0: log("prompt %d: %d tokens" % (i, u["prompt_tokens"]))
loops(4, T0 + 440, ctx)
log("phase busy-waiting (80 s, 12 parallel)")
loops(12, T0 + 520, lambda i, k: chat("請用繁體中文寫約八百字說明：" + TOPICS[(i + k) % 6], 800))
log("phase idle-2 (90 s, no requests)", dict(cnt)); time.sleep(max(0, T0 + 615 - time.time()))
log("done", dict(cnt))
