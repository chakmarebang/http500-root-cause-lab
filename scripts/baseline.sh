#!/usr/bin/env bash
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8080}"
for path in /nginx-health /health/live /health/ready /api/items; do
  echo
  echo "===== ${path} ====="
  curl --max-time 5 -sS -i "${BASE}${path}" || true
 done
