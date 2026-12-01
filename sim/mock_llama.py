#!/usr/bin/env python3
"""Stand-in for the llama.cpp server. It answers /v1/chat/completions and prints the same log lines as
llama.cpp b10752, so the collector reads it exactly like the real qwen38-prod. It runs no model.

Request headers decide the outcome, so a test knows the right answer in advance:
  X-Sim-Tokens-In / X-Sim-Tokens-Out   token counts to report (default 100 / 50)
  X-Sim-Ms                             generation time in ms (default 200)
  X-Sim-Fail: 1                        print a send_error line and answer HTTP 500
  X-Sim-Split-Ms                       wait this long between the "prompt eval" and "eval" log lines
"""
import itertools, json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SLOTS = 4
slots = threading.Semaphore(SLOTS)
free = list(range(SLOTS))
tasks = itertools.count(0)          # task ids restart at 0 with the process, as in llama.cpp
lock = threading.Lock()
T0 = time.monotonic()


def log(text):
    with lock:                      # one write per line: lines never interleave
        sys.stdout.write(f"{time.monotonic() - T0:.2f}.{threading.get_ident() % 1000:03d}.{int(time.monotonic() * 1e6) % 1000:03d} {text}\n")
        sys.stdout.flush()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def reply(self, code, body):
        data = json.dumps(body).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass                     # the client went away; the log lines are already printed

    def do_GET(self):
        if self.path in ("/health", "/v1/models"):
            self.reply(200, {"status": "ok", "data": [{"id": "sim-qwen"}]})
        else:
            self.reply(404, {"error": {"message": "File Not Found", "code": 404}})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path != "/v1/chat/completions":
            return self.reply(404, {"error": {"message": "File Not Found", "code": 404}})
        h = self.headers
        tin, tout = int(h.get("X-Sim-Tokens-In", 100)), int(h.get("X-Sim-Tokens-Out", 50))
        ms, split = float(h.get("X-Sim-Ms", 200)), float(h.get("X-Sim-Split-Ms", 0))
        with slots:                  # 4 slots; further requests wait here, as on the real server
            with lock: slot = free.pop()
            task = next(tasks)
            try:
                log(f"I srv  params_from_: Chat format: peg-native")
                log(f"I slot get_availabl: id {slot:2d} | task -1 | selected slot by LRU, t_last = 1")
                log(f"I slot launch_slot_: id {slot:2d} | task {task} | processing task, is_child = 0")
                log(f"I slot update_slots: id {slot:2d} | task {task} | new prompt, n_ctx_slot = 65536, n_keep = 0, task.n_tokens = {tin}")
                log(f"I slot update_slots: id {slot:2d} | task {task} | prompt processing progress, n_tokens = {tin}, batch.n_tokens = {tin}, progress = 1.000000")
                log(f"I slot update_slots: id {slot:2d} | task {task} | prompt done, n_tokens = {tin}, batch.n_tokens = {tin}")
                time.sleep(ms / 1000)
                if h.get("X-Sim-Fail") == "1":
                    log(f"E srv    send_error: task id = {task}, error: simulated failure")
                    log(f"I slot      release: id {slot:2d} | task {task} | stop processing: n_tokens = {tin}, truncated = 0")
                    return self.reply(500, {"error": {"code": 500, "message": "simulated failure", "type": "server_error"}})
                log(f"I slot print_timing: id {slot:2d} | task {task} | prompt eval time = {ms * 0.1:10.2f} ms / {tin:5d} tokens ({0.1:8.2f} ms per token, {9999.0:8.2f} tokens per second)")
                if split: time.sleep(split / 1000)
                log(f"I slot print_timing: id {slot:2d} | task {task} |        eval time = {ms * 0.9:10.2f} ms / {tout:5d} tokens ({0.9:8.2f} ms per token, {1111.0:8.2f} tokens per second)")
                log(f"I slot print_timing: id {slot:2d} | task {task} |       total time = {ms:10.2f} ms / {tin + tout:5d} tokens")
                log(f"I slot      release: id {slot:2d} | task {task} | stop processing: n_tokens = {tin + tout}, truncated = 0")
                log(f"I srv  update_slots: all slots are idle")
                log(f"I srv  log_server_r: done request: POST /v1/chat/completions 127.0.0.1 200")
            finally:
                with lock: free.append(slot)
        self.reply(200, {"id": f"sim-{task}", "object": "chat.completion", "model": "sim-qwen",
                         "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                         "usage": {"prompt_tokens": tin, "completion_tokens": tout, "total_tokens": tin + tout}})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 512


if __name__ == "__main__":
    log("I srv          main: simulated llama.cpp server listening on 0.0.0.0:8080 (4 slots)")
    Server(("0.0.0.0", 8080), Handler).serve_forever()
