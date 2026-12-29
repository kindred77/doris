#!/bin/bash
# Start a non-overlapping run and its local temperature monitor.
set -euo pipefail
cd "$(dirname "$0")/.."
name="${1:?run name required}"
[[ "$name" =~ ^[a-zA-Z0-9_-]+$ ]]
unit="kindred-pk-$(date +%s).service"
log="$PWD/result/runs/$name.log"
mkdir -p result/runs
systemd-run --user --unit="$unit" --working-directory="$PWD" \
  -p "StandardOutput=append:$log" -p "StandardError=append:$log" \
  /usr/bin/python3 -u scripts/run.py "$@" --preheat
for i in {1..60}; do
  [[ -d "result/runs/$name" ]] && break
  sleep 1
done
systemd-run --user --working-directory="$PWD" /usr/bin/python3 scripts/thermal.py "$unit" "$name"
