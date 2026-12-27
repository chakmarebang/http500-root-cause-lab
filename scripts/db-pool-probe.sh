#!/usr/bin/env bash
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8080}"
# Exactly three concurrent requests; each holds a DB connection for 1.5 seconds.
# Deliberately bounded for this local lab; do not aim it at other systems.
pids=()
for _ in 1 2 3; do
  curl --max-time 8 -sS -i "${BASE}/lab/fault/db-hold?seconds=1.5" &
  pids+=("$!")
done
for pid in "${pids[@]}"; do
  wait "$pid" || true
done
