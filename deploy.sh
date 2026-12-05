#!/usr/bin/env bash
# Build and start the usage dashboard on this machine. Running it again updates it; the data is kept.
#
#   bash deploy.sh             production: reads 10.20.30.23 over SSH (read-only), serves port 8090
#   bash deploy.sh --staging   test copy: reads the usage-sim-* containers on this machine, serves 127.0.0.1:8091
#
# Settings (environment): PORT, BIND, SSH_TARGET, SSH_KEY,
#   INTERVAL (seconds between reads in the day hours; production 600),
#   INTERVAL_NIGHT (seconds between reads in the other hours; production 900),
#   DAY_HOURS (the day hours in Taiwan time as FROM-TO; 8-20 means from 08:00 until 20:00),
#   STATUS_INTERVAL (seconds between the light reads of the Qwen load; production 30; 0 = no load section),
#   HARDWARE=off (never run the daily hardware query on the server; the page then has no hardware section),
#   TEMPS=off (never run the temperature query on the server; the page then has no temperature section)
#   RESOURCES=off (the light read asks for no CPU, GPU, memory or SSD figures; the page then shows only the engine load)
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
die() { echo "deploy.sh: $*" >&2; exit 1; }

IMAGE=local/usage-dashboard:2.4
WEB_IMAGE=local/usage-dashboard-web:2.4
if [ "${1:-}" = "--staging" ]; then
  MODE=staging; NAME=usage-dashboard-stg
  PORT=${PORT:-8091}; BIND=${BIND:-127.0.0.1}; INTERVAL=${INTERVAL:-30}; INTERVAL_NIGHT=${INTERVAL_NIGHT:-$INTERVAL}
else
  MODE=production; NAME=usage-dashboard
  PORT=${PORT:-8090}; BIND=${BIND:-0.0.0.0}; INTERVAL=${INTERVAL:-600}; INTERVAL_NIGHT=${INTERVAL_NIGHT:-900}
  SSH_TARGET=${SSH_TARGET:-llm@10.20.30.23}; SSH_KEY=${SSH_KEY:-$HOME/.ssh/id_ed25519}
fi
DAY_HOURS=${DAY_HOURS:-8-20}
STATUS_INTERVAL=${STATUS_INTERVAL:-30}
[[ $STATUS_INTERVAL =~ ^(0|[1-9][0-9]*)$ ]] || die "STATUS_INTERVAL must be whole seconds, for example 30; 0 turns the load section off"
[[ $INTERVAL =~ ^[1-9][0-9]*$ && $INTERVAL_NIGHT =~ ^[1-9][0-9]*$ ]] || die "INTERVAL and INTERVAL_NIGHT must be whole seconds, for example 600"
[[ $DAY_HOURS =~ ^(0?[0-9]|1[0-9]|2[0-3])-(0?[0-9]|1[0-9]|2[0-4])$ ]] || die "DAY_HOURS must look like 8-20 (hours from 0 to 24)"

# 1. Never take a port that something else uses, and never download an image.
other=$(docker ps -a --filter "publish=$PORT" --format '{{.Names}}' | grep -vx "$NAME-web" || true)
[ -z "$other" ] || die "port $PORT is already published by container: $other"
if ! docker ps --format '{{.Names}}' | grep -qx "$NAME-web"; then
  [ -z "$(ss -Hltn "sport = :$PORT")" ] || die "port $PORT is in use by another program"
fi
for base in python:3.12-slim nginx:1.27-alpine; do
  docker image inspect "$base" >/dev/null 2>&1 || die "base image $base is not on this machine; not downloading it"
done

# 2. Production only: the server's host key must already be known, and the key must work.
if [ "$MODE" = production ]; then
  [ -r "$SSH_KEY" ] || die "SSH key $SSH_KEY not found"
  host=${SSH_TARGET#*@}
  mkdir -p run
  ssh-keygen -F "$host" 2>/dev/null | grep -v '^#' > run/known_hosts.new || true
  [ -s run/known_hosts.new ] || die "no known host key for $host; run 'ssh $SSH_TARGET' once by hand and check the key first"
  mv run/known_hosts.new run/known_hosts; chmod 644 run/known_hosts
  ssh -F /dev/null -T -i "$SSH_KEY" -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
      -o UserKnownHostsFile="$PWD/run/known_hosts" -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=10 \
      "$SSH_TARGET" 'docker ps -q >/dev/null' || die "cannot run 'docker ps' on $SSH_TARGET with $SSH_KEY"
fi

# 3. Build. The collector image runs as this user's uid so it can read the key file.
docker build -q -t "$IMAGE" --build-arg UID="$(id -u)" -f Dockerfile . >/dev/null
docker build -q -t "$WEB_IMAGE" -f Dockerfile.web . >/dev/null

# 4. Start. Only containers named $NAME-* are replaced.
docker rm -f "$NAME-collector" "$NAME-web" >/dev/null 2>&1 || true
collector=(--name "$NAME-collector" --restart unless-stopped --read-only --tmpfs /tmp
           --cap-drop ALL --security-opt no-new-privileges --cpus 0.5 --memory 256m --pids-limit 64
           --log-opt max-size=5m --log-opt max-file=3 --label tn.service=usage-dashboard
           -e USAGE_INTERVAL="$INTERVAL" -e USAGE_INTERVAL_NIGHT="$INTERVAL_NIGHT" -e USAGE_DAY_HOURS="$DAY_HOURS"
           -e USAGE_STATUS_INTERVAL="$STATUS_INTERVAL"
           -v "$NAME-data":/data -v "$NAME-www":/www)
[ "${HARDWARE:-on}" = off ] && collector+=(-e USAGE_HW_REFRESH=0)   # no hardware query on the server, no hardware section
[ "${RESOURCES:-on}" = off ] && collector+=(-e USAGE_RESOURCES=0)   # no CPU, GPU, memory or SSD figures in the light read
[ "${TEMPS:-on}" = off ] && collector+=(-e USAGE_TEMPS=0)             # no temperature query on the server, no temperature section
if [ "$MODE" = production ]; then
  collector+=(-e USAGE_SSH_TARGET="$SSH_TARGET"
              -v "$SSH_KEY":/run/usage/id_key:ro -v "$PWD/run/known_hosts":/run/usage/known_hosts:ro)
else
  # Test copy only: it reads this machine's Docker logs, so it gets the Docker socket. It has no network at all,
  # and its patterns match only the usage-sim-* containers. Remove it after the test (remove.sh --staging).
  collector+=(--network none --group-add "$(stat -c %g /var/run/docker.sock)"
              -v /var/run/docker.sock:/var/run/docker.sock -v "$(command -v docker)":/usr/local/bin/docker:ro
              -e USAGE_TAIL=5000 -e USAGE_SOURCE_LABEL="localhost (simulation)" -e USAGE_HW_FIXTURE=/app/hw-sample.txt
              -e USAGE_BANNER="SIMULATION: these numbers come from simulated traffic on this machine, not from real usage"
              -e USAGE_SERVICES='[{"id":"qwen","label":"Qwen3.8-27B","role":"Chat and vision","port":18000,"parser":"llama","match":"^usage-sim-qwen$"},{"id":"tea","label":"TEA-ASR-1.1","role":"Speech recognition","port":18001,"parser":"nginx","match":"^usage-sim-tea$"},{"id":"breeze","label":"Breeze-ASR-25","role":"Speech recognition","port":18002,"parser":"nginx","match":"^usage-sim-breeze$"}]')
fi
# The two volumes must belong to the collector's user. (Docker fills an empty volume from the first image that
# mounts it; nginx would otherwise fill the page volume with its own files, owned by root.)
docker run --rm --network none --user 0:0 --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint sh \
  -v "$NAME-data":/data -v "$NAME-www":/www "$IMAGE" -c 'chown usage:usage /data /www && rm -f /www/50x.html'
docker run -d "${collector[@]}" "$IMAGE" >/dev/null
docker run -d --name "$NAME-web" --restart unless-stopped --read-only \
  --tmpfs /var/cache/nginx --tmpfs /var/run --tmpfs /tmp \
  --cap-drop ALL --cap-add CHOWN --cap-add SETUID --cap-add SETGID --cap-add NET_BIND_SERVICE \
  --security-opt no-new-privileges --cpus 0.25 --memory 64m --pids-limit 32 \
  --log-opt max-size=5m --log-opt max-file=3 --label tn.service=usage-dashboard \
  -p "$BIND:$PORT":80 -v "$NAME-www":/usr/share/nginx/html:ro,nocopy "$WEB_IMAGE" >/dev/null

# 5. Wait for the first page (the first pass reads the whole history once).
for _ in $(seq 90); do
  curl -fsS -o /dev/null "http://127.0.0.1:$PORT/data.json" 2>/dev/null && break
  sleep 2
done
curl -fsS -o /dev/null "http://127.0.0.1:$PORT/data.json" || die "no page after 180 s; see: docker logs $NAME-collector"
docker logs --tail 3 "$NAME-collector" 2>&1 | sed 's/^/  /'
echo "$MODE dashboard: http://${BIND/0.0.0.0/$(hostname -I | awk '{print $1}')}:$PORT/"
