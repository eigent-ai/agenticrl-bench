#!/bin/bash
set -euo pipefail
# Only the dedicated trial uid in the isolated Harbor environment.
test "$(id -u)" -eq 0
test "${DTE_LAB_SANDBOX:-}" = harbor
test "$(id -u agent)" -gt 0
test "$(realpath -- "$0")" = /opt/dtelab/collect.sh
test -f /opt/dtelab/starter.zip
for i in $(seq 1 16); do
    states=$(ps -u agent -o stat=) || test "$?" = 1
    if ! grep -qE '^[[:space:]]*[^Z[:space:]]' <<< "$states"; then break; fi
    test "$i" -lt 16 || exit 70
    pkill -KILL -u agent || test "$?" = 1
    sleep 1
done
exec python3 -IB /opt/dtelab/collect.py
