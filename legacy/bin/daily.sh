#!/bin/bash
# 매일 1회 수집. cron에서 호출한다.
# flock은 collect.py 안에서도 걸지만, cron이 겹칠 때 파이썬을 띄우는
# 비용조차 아끼려고 여기서도 한 번 막는다.
set -uo pipefail
cd /home/baesangik/Desktop/flymetothedeal || exit 1

LOG_DIR=data/logs
mkdir -p "$LOG_DIR"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

exec >>"$LOG_DIR/collect_$(date -u +%Y%m).log" 2>&1
echo "=== run start $STAMP ==="

flock -n data/cron.lock .venv/bin/python -m ftd.collect --spacing 5
rc=$?

echo "=== run end rc=$rc $(date -u +%Y%m%dT%H%M%SZ) ==="
exit $rc
