#!/usr/bin/env bash
# Start the simulated services (usage-sim-*). They listen on 127.0.0.1 only.
#   bash up.sh            start everything that is not running
#   bash up.sh <name>     remove and recreate one of: qwen, tea, breeze (a new container id, an empty log)
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
PY=local/usage-dashboard:2.0; NGINX=nginx:1.27-alpine
common=(--restart no --cap-drop ALL --security-opt no-new-privileges --memory 256m --pids-limit 600
        --log-opt max-size=200m --log-opt max-file=2 --label tn.service=usage-sim)

qwen() {
  docker run -d --name usage-sim-qwen "${common[@]}" --no-healthcheck --read-only --cpus 1 -p 127.0.0.1:18000:8080 \
    -v "$PWD/mock_llama.py":/sim/mock_llama.py:ro --entrypoint python3 "$PY" /sim/mock_llama.py >/dev/null
}
gateway() {   # $1 = tea|breeze, $2 = port
  docker run -d --name "usage-sim-$1" "${common[@]}" --cpus 1 -p "127.0.0.1:$2:80" \
    --cap-add CHOWN --cap-add SETUID --cap-add SETGID --cap-add NET_BIND_SERVICE \
    -v "$PWD/gateway.conf":/etc/nginx/conf.d/default.conf:ro "$NGINX" >/dev/null
  docker run -d --name "usage-sim-asr-backend-$1" "${common[@]}" --no-healthcheck --read-only --cpus 1 --network "container:usage-sim-$1" \
    -v "$PWD/mock_asr.py":/sim/mock_asr.py:ro --entrypoint python3 "$PY" /sim/mock_asr.py >/dev/null
}
running() { docker ps --format '{{.Names}}' | grep -qx "$1"; }
port() { case $1 in tea) echo 18001;; breeze) echo 18002;; esac; }

case "${1:-all}" in
  all)
    running usage-sim-qwen || { docker rm -f usage-sim-qwen >/dev/null 2>&1 || true; qwen; }
    for g in tea breeze; do
      if ! running "usage-sim-$g"; then
        docker rm -f "usage-sim-asr-backend-$g" "usage-sim-$g" >/dev/null 2>&1 || true; gateway "$g" "$(port "$g")"
      elif ! running "usage-sim-asr-backend-$g"; then
        docker start "usage-sim-asr-backend-$g" >/dev/null
      fi
    done ;;
  qwen) docker rm -f usage-sim-qwen >/dev/null 2>&1 || true; qwen ;;
  tea|breeze) docker rm -f "usage-sim-asr-backend-$1" "usage-sim-$1" >/dev/null 2>&1 || true; gateway "$1" "$(port "$1")" ;;
  *) echo "usage: up.sh [qwen|tea|breeze]" >&2; exit 2 ;;
esac
for url in http://127.0.0.1:18000/health http://127.0.0.1:18001/v1/models http://127.0.0.1:18002/v1/models; do
  for _ in $(seq 40); do curl -fsS -o /dev/null "$url" 2>/dev/null && break; sleep 0.25; done
  curl -fsS -o /dev/null "$url" || { echo "up.sh: $url did not answer" >&2; exit 1; }
done
docker ps --filter name=usage-sim- --format '  {{.Names}}  {{.Status}}  {{.Ports}}'
