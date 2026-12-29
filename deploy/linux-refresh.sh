#!/bin/bash
# Linux cron 与 SSH 手动抓取共用 run.sh 的刷新锁。
set -eu
cd "$HOME/local_rss"
umask 077
export PATH="/usr/local/bin:/usr/bin:/bin"
export PYTHON="$PWD/.venv/bin/python"
if [ -x "$PWD/.chrome-release/opt/google/chrome/google-chrome" ]; then
  export LOCAL_RSS_CHROME="$PWD/.chrome-release/opt/google/chrome/google-chrome"
fi
if [ "$#" -ne 0 ]; then
  exec ./run.sh "$@"
fi
mkdir -p logs
log="logs/refresh-$(date +%F).log"
export LOCAL_RSS_CRON=1
exec >>"$log" 2>&1
echo "[$(date '+%F %T')] 调度"
find logs -name 'refresh-????-??-??.log' -type f -mtime +45 -delete
code=0
./run.sh || code=$?
./deploy/linux-backup.sh || code=1
# 给 Hub 留出回调时间，避免把刚发出的通知报为未确认。
sleep 15
"$PYTHON" rss.py --status --json | "$PYTHON" deploy/heartbeat.py "$code"
exit "$code"
