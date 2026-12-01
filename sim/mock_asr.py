#!/usr/bin/env python3
"""Stand-in for an ASR backend behind a real nginx gateway. It transcribes nothing.

  X-Sim-Status: 401|403|429|500|503   answer with that status (default 200)
  X-Sim-Ms: <n>                       processing time in ms (default 100)
"""
import json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass      # the gateway's access log is the only log that matters

    def reply(self, code, body):
        data = json.dumps(body).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass

    def do_GET(self):
        self.reply(200 if self.path.split("?")[0] in ("/v1/models", "/health") else 404, {"data": []})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.split("?")[0].rstrip("/").replace("//", "/") != "/v1/audio/transcriptions":
            return self.reply(404, {"error": "not found"})
        time.sleep(float(self.headers.get("X-Sim-Ms", 100)) / 1000)
        code = int(self.headers.get("X-Sim-Status", 200))
        self.reply(code, {"text": "模擬辨識結果"} if code == 200 else {"error": f"simulated {code}"})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 512


if __name__ == "__main__":
    Server(("127.0.0.1", 9000), Handler).serve_forever()
