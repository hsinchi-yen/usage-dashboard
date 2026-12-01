#!/usr/bin/env bash
# Start the test side again from nothing: new simulated services, an empty staging dashboard, a new ledger.
# The old ledger is kept under a dated name. The production dashboard (:8090) is not touched.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
A=acceptance/2026-11-19
bash remove.sh --staging
bash sim/down.sh
if [ -f "$A/ledger.jsonl" ]; then mv "$A/ledger.jsonl" "$A/ledger-before-$(date +%H%M%S).jsonl"; fi
bash sim/up.sh
bash deploy.sh --staging
