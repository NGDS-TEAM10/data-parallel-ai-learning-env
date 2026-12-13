#!/bin/bash
set -euo pipefail
cd "$1"
shift
exec 9>supervisor.lock
flock -n 9
export PYTHONDONTWRITEBYTECODE=1
runner=experiment/exp3/run.py
finish=experiment/exp3/finish.py
until test -f results/stage1/COMPLETE; do
    if ! pgrep -f 'python3 -u experiment/exp3/run.py (preflight|stage1) --output \.' >/dev/null; then
        printf '%s Stage 1 stopped before completing. See stage1.log.\n' "$(date -Iseconds)"
        exit 1
    fi
    sleep 30
done
printf '%s Stage 1 complete. Selecting detector and preparing matched V6 control.\n' "$(date -Iseconds)"
python3 -u "$finish" prepare .
python3 -u "$runner" preflight-v6 --output .
python3 -u "$runner" stage2 --output . "$@"
python3 -u "$finish" report .
date -Iseconds > results/FINALIZED
printf '%s Exp3 finished.\n' "$(date -Iseconds)"
