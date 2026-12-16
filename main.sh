#!/usr/bin/env bash
# local_rss 本地手动入口。
#
#   ./main.sh                    增量刷新（全部源）
#   ./main.sh force              强制刷新：忽略增量缓存，翻满 max_pages 重抓重渲
#   ./main.sh zhihu-kvxjr369f    只跑指定源（缺省跑 config.yaml 里全部启用的源）
#   ./main.sh force bilibili-follow   两者组合
#   ./main.sh clean              关掉 session 里遗留的浏览器标签页
#                                （daemon 没登记上的孤儿标签它够不着，只能手动在浏览器里关）
#   ./main.sh ping [源]          只 ping hub 通知有更新（不抓取，用来验证 hub 链路）
#   ./main.sh archive            看各源的持续归档（文件数 / 体积 / 条数 / 时间范围）
#   ./main.sh archive dump <源> [--limit N] [--grep 词] [--json]
#                                导出某个源的历史条目（默认最新的在前，全部）
#   ./main.sh status             看 launchd 定时任务 / pm2 进程 / 订阅地址 / 数据概览
#   ./main.sh log [行数]         看最近抓取日志（默认 20 行）
#   ./main.sh restart|stop|start 控制定时抓取、HTTP 和 Hub 服务
#
# RSS 内容变化时会让 SwiftBar 插件触发 NetNewsWire 刷新（个别源失败、其余源已
# 更新时也会）。默认等本机 hub 确认推送，最多 8 秒；设置 NNW_REFRESH_DELAY
# 可改用固定等待秒数（0 表示立即触发）。
#
# 手动优先级高于定时任务：撞上正在跑的那次刷新时，定时任务会跳过，而这里会
# 先把它干掉再接管（后台那次可能已经卡住了）。不想接管就
# `LOCAL_RSS_TAKEOVER=0 ./main.sh`。
#
# force 和普通刷新的区别：
#   普通刷新是增量的 —— 从第 1 页开始，整页都是已有记录就停止翻页，通常 1 秒结束。
#   force 假装本地什么都没有，翻满 max_pages 把所有页重抓一遍并重新渲染，
#   用于「改了标题/头像/播放器这类渲染逻辑，想让存量条目也更新」的场景。
#   force **不会清空 state**，所以知乎已经抓好的全文不会被冲掉。
#   想看不同过滤器/关键词的效果不需要 force —— 那些规则每次都作用在完整列表上。
#
# 彻底重来（会丢知乎全文，需要重新分批补齐）：
#   rm state/*.json && ./main.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

# 只给手动抓取设置接管标记，避免 PM2 创建进程时把它存入定时任务的环境。
manual_refresh() {
  export LOCAL_RSS_TAKEOVER="${LOCAL_RSS_TAKEOVER:-1}"
  exec "$SCRIPT_DIR/run.sh" "$@"
}

PORT="$(grep -oE "PORT: *'[0-9]+'" ecosystem.config.js 2>/dev/null | grep -oE '[0-9]+' | head -1)"
PORT="${PORT:-8666}"
LOG_FILE="$SCRIPT_DIR/logs/pm2-out.log"
LABEL=com.localrss.refresh
DOMAIN="gui/$(id -u)"
AGENT="$HOME/Library/LaunchAgents/$LABEL.plist"

# 跟 pm2 相关但只在需要时才要求它存在
need_pm2() {
  command -v pm2 >/dev/null 2>&1 || { echo "找不到 pm2，请先安装：npm i -g pm2"; exit 1; }
}

schedule_loaded() {
  launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1
}

cmd_services() {
  need_pm2
  if [ "$1" = stop ]; then
    launchctl disable "$DOMAIN/$LABEL" || return 1
    if schedule_loaded; then launchctl bootout "$DOMAIN/$LABEL" || return 1; fi
    pm2 stop local-rss local-rss-http local-rss-hub
    return
  fi

  plutil -lint "deploy/$LABEL.plist" || return 1
  mkdir -p "$HOME/Library/LaunchAgents" "$SCRIPT_DIR/logs" || return 1
  if schedule_loaded; then launchctl bootout "$DOMAIN/$LABEL" || return 1; fi
  install -m 644 "deploy/$LABEL.plist" "$AGENT" || return 1
  launchctl enable "$DOMAIN/$LABEL" || return 1
  launchctl bootstrap "$DOMAIN" "$AGENT" || return 1
  # 重新读取配置，确保旧版 PM2 的 cron_restart 被关闭。
  pm2 startOrRestart ecosystem.config.js
}

cmd_status() {
  need_pm2
  echo "== launchd 定时抓取 =="
  if schedule_loaded; then
    launchctl print "$DOMAIN/$LABEL" | awk '
      /"Minute" =>/ {printf "  每小时 %02d 分\n", $NF}
      /last exit code =/ {print "  最近一次调度退出码 " $NF}'
  else
    echo "  未加载，运行 ./main.sh start 启用"
  fi
  echo "== pm2 进程 =="
  pm2 list 2>/dev/null | grep -E "^\│ id|local-rss" || echo "  （没有 local-rss 相关进程，运行 ./main.sh start）"

  local tsip
  tsip="$(tailscale ip -4 2>/dev/null | head -1)"
  echo
  echo "== 订阅地址 =="
  echo "  本机    http://127.0.0.1:$PORT/<feed-id>.xml"
  [ -n "$tsip" ] && echo "  tailnet http://$tsip:$PORT/<feed-id>.xml"
  local hub
  hub="$(python3 - <<'PY'
import yaml
try:
    cfg = yaml.safe_load(open('config.yaml', encoding='utf-8')) or {}
except Exception:
    cfg = {}
print(((cfg.get('output') or {}).get('hub_url') or '').strip())
PY
)"
  [ -n "$hub" ] && echo "  hub     $hub"
  if command -v tailscale >/dev/null 2>&1; then
    tailscale serve status 2>/dev/null | head -1 | sed 's/^/  转发    /'
  fi

  echo
  echo "== 输出 =="
  local f n ts
  for f in "$SCRIPT_DIR"/output/*.xml; do
    [ -e "$f" ] || { echo "  （还没有生成任何 feed）"; break; }
    n="$(grep -c '<item>' "$f")"
    ts="$(stat -f '%Sm' -t '%m-%d %H:%M' "$f")"
    printf "  %-28s %4s 条   %s   %s\n" "$(basename "$f")" "$n" "$ts" "$(du -h "$f" | cut -f1)"
  done

  echo
  echo "== 状态 =="
  for f in "$SCRIPT_DIR"/state/*.json; do
    [ -e "$f" ] || break
    python3 - "$f" <<'PY'
import json, sys
p = sys.argv[1]
d = json.load(open(p, encoding='utf-8'))
items = d.get('items', [])
locked = sum(1 for i in items if (i.get('extra') or {}).get('content_locked'))
extra = f"   全文 {locked} 条" if locked else ""
print(f"  {p.split('/')[-1]:<28} {len(items):>4} 条{extra}   updated {d.get('updated','?')}")
PY
  done

  echo
  python3 "$SCRIPT_DIR/rss.py" --archive-stats 2>/dev/null || {
    echo "== 归档 =="
    echo "  （读取失败）"
  }

  echo
  echo "== 关键配置 =="
  grep -E "^[[:space:]]+(PORT|HOST):" ecosystem.config.js | sed 's/^/  /'
}

cmd_log() {
  local n="${1:-20}"
  [ -f "$LOG_FILE" ] || { echo "还没有日志（$LOG_FILE）"; return; }
  tail -n "$n" "$LOG_FILE"
}

cmd_clean() {
  python3 "$SCRIPT_DIR/rss.py" --clean
}

# --ping 不需要浏览器，所以不走 run.sh（省得 WebBridge 没开就拒绝执行）。
# PATH 已经在上面补过了。
cmd_ping() {
  python3 "$SCRIPT_DIR/rss.py" --ping "$@"
}

# 归档查询同样不需要浏览器：只读 archive/ 里的本地文件。
#   ./main.sh archive                              看各源概览
#   ./main.sh archive dump <源> [--limit N] [--grep 词] [--json]
cmd_archive() {
  if [ "${1:-}" = "dump" ]; then
    shift
    [ $# -ge 1 ] || { echo "用法：./main.sh archive dump <源 id> [--limit N] [--grep 词]" >&2; return 2; }
    python3 "$SCRIPT_DIR/rss.py" --archive-dump "$@"
  else
    python3 "$SCRIPT_DIR/rss.py" --archive-stats "$@"
  fi
}

usage() {
  awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"
}

case "${1:-}" in
  "" )        manual_refresh ;;
  force)      shift; manual_refresh --force "$@" ;;
  clean)      shift; cmd_clean "$@" ;;
  ping)       shift; cmd_ping "$@" ;;
  archive)    shift; cmd_archive "$@" ;;
  status)     shift; cmd_status "$@" ;;
  log)        shift; cmd_log "$@" ;;
  restart|stop|start) cmd_services "$1" ;;
  -h|--help|help) usage ;;
  * )         manual_refresh "$@" ;;
esac
