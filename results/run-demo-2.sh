#!/bin/bash
# Timestamp (UTC) every line of the demo run and tee it to results/runs/<date>/
cd ~/projects/2026-09-22/local-kubernetes-observ || exit 1
LOG=results/runs/2026-11-27/demo-run-2.log
mkdir -p results/runs/2026-11-27
set -o pipefail
stdbuf -oL -eL make PY=python3 demo 2>&1 \
  | python3 -u -c 'import sys, datetime
for line in sys.stdin:
    sys.stdout.write(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ ") + line)
    sys.stdout.flush()' \
  | tee -a "$LOG"
rc=$?
echo "MAKE_EXIT=${rc}  (UTC $(date -u +%FT%TZ))" | tee -a "$LOG"
exit "$rc"
