#!/usr/bin/env bash
# local_rss 定时刷新入口（给 launchd / cron / pm2 用）。
#
# 和直接跑 `python3 rss.py` 的区别：
#   1. 补上 cron/launchd 里缺失的 PATH
#   2. 授权 rss.py 按需启动 WebBridge，与本地和直连源并行
#
# 浏览器没窗口（扩展会掉线）不在这里管 —— rss.py 的 check_bridge 会按
# config.yaml 的 bridge.browser 自己把窗口开出来。
# 标签页清理由 rss.py 自己负责（结束时 close_session），这里不用管。
#
# launchd 定时通知 PM2 执行一次。定时刷新不能抢走手动刷新正在用的标签页。
# 定时触发撞上在跑的那次就跳过；手动触发（LOCAL_RSS_TAKEOVER=1，由 main.sh 设）
# 则把在跑的那次干掉接管 —— 详见下面的单实例锁。

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
cd "$SCRIPT_DIR" || exit 1

PYTHON="${PYTHON:-python3}"
WEBBRIDGE_BIN="${HOME}/.kimi-webbridge/bin/kimi-webbridge"

# cron/launchd 的 PATH 极简，python3 可能找不到
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# fd 9 跟着 run.sh 和 rss.py 活到本轮退出。fd 8 只在抢锁期间持有：
# 两次手动触发不能同时给同一个 rss.py 发 TERM，第二次 TERM 会跳过标签页清理。
# launchd 和手动终端可能使用不同的 TMPDIR，同一项目必须锁住同一文件。
# 只读部署可把 LOCAL_RSS_LOCK_DIR 统一指向一个可写的私有目录。
LOCK_DIR="${LOCAL_RSS_LOCK_DIR:-$SCRIPT_DIR/state/.locks}"
LOCK_FILE="$LOCK_DIR/refresh.lock"
LEGACY_LOCK="${TMPDIR:-/tmp}/local-rss-run.lock"
TAKEOVER="${LOCAL_RSS_TAKEOVER:-0}"
# 维护命令不参与接管。下文核对已有进程时也使用这份列表。
maintenance_flag='(^|[[:space:]])(-h|--(help|check|status|schedule|list|list-types|archive-stats|archive-dump|ping|clean|json|grep|limit))([[:space:]]|=|$)'
maintenance=""
for arg in "$@"; do
  [ "$arg" != -- ] || break
  if [[ "$arg" =~ $maintenance_flag ]]; then
    maintenance="维护命令"
    [ "$arg" != --clean ] || maintenance="标签页清理"
    unset LOCAL_RSS_WEBBRIDGE_BIN
    break
  fi
done
scheduled=0
if { [ -n "${pm_id:-}" ] || [ "${LOCAL_RSS_CRON:-0}" = 1 ]; } && [ "$TAKEOVER" != 1 ] && [ "$#" -eq 0 ]; then
  scheduled=1
fi

# <> 不截断文件。拿到锁后只通过已验证的 fd 更新，避免按路径重开另一个文件。
if [[ -L "$LOCK_FILE" || -L "$LOCK_FILE.gate" ]]; then
  log "拒绝使用指向其他文件的刷新锁（${LOCK_FILE}）" >&2
  exit 1
fi
old_umask="$(umask)"
umask 077
mkdir -p "$LOCK_DIR" || exit 1
exec 8<>"$LOCK_FILE.gate" || exit 1
exec 9<>"$LOCK_FILE" || exit 1
umask "$old_umask"

try_lock() {
  local result rc
  result="$("$PYTHON" - "$LOCK_FILE" "$$" "$scheduled" "$LEGACY_LOCK" <<'PYLOCK'
import fcntl, os, stat, sys, time

path, pid, scheduled, legacy = sys.argv[1:]
for fd, name in ((8, path + ".gate"), (9, path)):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
            or not os.path.samestat(info, os.lstat(name))):
        sys.exit(f"拒绝使用不安全的锁文件：{name}")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("gate" if fd == 8 else "busy")
        sys.exit(0)

# 锁文件第一行是 shell pid，第二行是最近一次定时刷新的完成时间。
# 唤醒补跑可能紧挨下一次定时触发，手动刷新和指定源的调用不受限制。
now = int(time.time())
lines = os.pread(9, 64, 0).splitlines()
if not lines:
    # 首次升级时尊重旧版尚未退出的任务和刚写入的时间。旧锁始终只读。
    try:
        old = os.open(legacy, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        pass
    else:
        try:
            info = os.fstat(old)
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1:
                try:
                    fcntl.flock(old, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    print("legacy")
                    sys.exit(0)
                lines = os.pread(old, 64, 0).splitlines()
        finally:
            os.close(old)
last = int(lines[1]) if len(lines) > 1 and lines[1].isdigit() else 0
if last > now:
    last = 0
data = f"{pid}\n{last}\n".encode()
# pwrite 保持 fd 9 的偏移量为 0，供本轮结束时用 >&9 覆盖时间。
if os.pwrite(9, data, 0) != len(data):
    sys.exit("无法完整写入刷新锁")
os.ftruncate(9, len(data))
print("recent" if scheduled == "1" and now - last < 60 else "acquired")
PYLOCK
)" || {
    rc=$?
    log "错误：检查刷新锁失败（退出码 ${rc}）" >&2
    exit "$rc"
  }
  case "$result" in
    acquired) return 0 ;;
    busy)
      # 清理和抓取使用同一批标签页，清理不能接管刷新，也不回收旧 daemon。
      if [ -n "$maintenance" ]; then
        log "刷新锁被占用，跳过本次${maintenance}"
        exit 0
      fi
      return 1 ;;
    gate) log "已有另一次刷新正在拿锁或接管，跳过本次重复触发"; exit 0 ;;
    legacy)
      log "旧版刷新尚未结束，跳过本次触发"
      [ "$TAKEOVER" != 1 ] || exit 1
      exit 0 ;;
    recent) log "上次定时刷新刚完成，跳过本次重复触发"; exit 0 ;;
    *) log "错误：刷新锁检查结果异常" >&2; exit 1 ;;
  esac
}

# lsof 只说明打开了文件。只认本项目的 Python 子进程（或继承了锁的孤儿），
# 不递归给它的父进程、子进程、普通读者或另一个正在等锁的 run.sh 发信号。
lock_target() {
  local owner owner_cmd="" parent=1 candidates pid line ppid cmd exe comm daemon=""
  local python_name='^[Pp]ython([0-9]+([.][0-9]+)*t?)?$'
  # launchd 的环境可能没有语言设置，macOS ps 在 C locale 会转义中文路径。
  if [[ "$OSTYPE" = darwin* ]]; then local -x LC_ALL=en_US.UTF-8; fi
  owner="$(head -n1 "$LOCK_FILE" 2>/dev/null)"
  if [[ "$owner" =~ ^[1-9][0-9]{0,8}$ ]] && [ "$owner" -gt 1 ]; then
    owner_cmd="$(ps -ww -p "$owner" -o command= 2>/dev/null)"
  fi
  # 登记的父进程还在时必须是本项目的 run.sh。只有父进程已退出，
  # 才允许接管被 pid 1 收养且确实打开了 fd 9 的孤儿刷新。
  if [ -n "$owner_cmd" ]; then
    exe="${owner_cmd%% *}"
    [[ "${exe##*/}" = bash && ! "$owner_cmd" =~ $maintenance_flag ]] || return
    case "${owner_cmd#* } " in
      "run.sh "*|"./run.sh "*|"$SCRIPT_DIR/run.sh "*|"$SCRIPT_DIR/./run.sh "*) parent="$owner" ;;
      *) return ;;
    esac
  fi
  if ! candidates="$(lsof -nP -a -d 9 -t "$LOCK_FILE" 2>/dev/null)"; then
    # 没有 lsof 时只查已核实的 run.sh 的直接子进程，不能遍历 pid 1 的子进程。
    [ "$parent" != 1 ] || return
    candidates="$(pgrep -P "$owner" 2>/dev/null)"
  fi
  for pid in $candidates; do
    [[ "$pid" =~ ^[1-9][0-9]{0,8}$ ]] && [ "$pid" -gt 1 ] && [ "$pid" != "$$" ] || continue
    line="$(ps -ww -p "$pid" -o ppid= -o command= 2>/dev/null)" || continue
    read -r ppid cmd <<< "$line"
    if [[ "$cmd " = *" $SCRIPT_DIR/rss.py "* && "$ppid" = "$parent" && ! "$cmd" =~ $maintenance_flag ]]; then
      # 命令参数里也可能有「python3 /项目/rss.py」，另查实际可执行文件。
      # macOS 的 comm 必须作为最后一列，放在 command 之前会被截断。
      comm="$(ps -ww -p "$pid" -o comm= 2>/dev/null)" || continue
      exe="${cmd%%" $SCRIPT_DIR/rss.py"*}"
      if [[ "${comm##*/}" =~ $python_name && "${exe##*/}" =~ $python_name &&
            ( "$exe" = "$comm" || "$exe" = "$PYTHON" || "$exe" != *[[:space:]]* ) ]]; then
        echo "refresh $pid"
        return
      fi
    fi
    # 兼容早期版本遗留的 fd 9，只有原刷新已退出且确认为该 daemon 才回收。
    if [[ "$ppid" = 1 && -z "$owner_cmd" && "$cmd " = "$WEBBRIDGE_BIN run "* ]]; then
      daemon="$pid"
    fi
  done
  [ -z "$daemon" ] || echo "bridge $daemon"
}

wait_for_lock() {
  local n="$1"
  while [ "$n" -gt 0 ]; do
    try_lock && return 0
    sleep 1
    n=$((n - 1))
  done
  try_lock
}

take_over() {
  local target pid
  if [ "$TAKEOVER" = 1 ]; then
    # 仅在确有锁冲突时启动一次离线检查。源名拼错或配置无效时不打断原任务。
    "$PYTHON" -c 'import sys
from localrss.cli import check_refresh_request
sys.exit(check_refresh_request(sys.argv[1:]))' "$@" || exit $?
  fi
  target="$(lock_target)"
  # 枚举期间上一轮可能已正常收尾，此时直接拿锁。
  try_lock && return 0
  if [ -z "$target" ]; then
    log "锁被占用，无法确认持有者，跳过本次（${LOCK_FILE}）"
    [ "$TAKEOVER" != 1 ] || exit 1
    exit 0
  fi
  pid="${target#* }"
  if [[ "$target" = "refresh "* ]]; then
    if [ "$TAKEOVER" != 1 ]; then
      log "已有一次刷新在跑（pid ${pid}），跳过本次重复触发"
      exit 0
    fi
    log "手动触发，接管正在跑的那次刷新（pid ${pid}）"
  else
    log "回收旧版 WebBridge 继承的刷新锁（pid ${pid}）"
  fi
  kill -TERM "$pid" 2>/dev/null || true
  if ! wait_for_lock 10; then
    # 不把超时期间新出现的进程列入强制结束名单。
    if [ "$(lock_target)" = "$target" ] && ! try_lock; then
      log "10 秒后仍未退出，强制结束 pid ${pid}（必要时运行 ./main.sh clean）"
      kill -KILL "$pid" 2>/dev/null || true
    fi
    if ! wait_for_lock 5; then
      log "错误：接管失败，锁仍被占用（${LOCK_FILE}）" >&2
      exit 1
    fi
  fi
  log "已接管，开始本次刷新"
}

try_lock || take_over "$@"
exec 8>&-

# 只有抓取浏览器源才授权启动 daemon。
if [ -z "$maintenance" ]; then
  export LOCAL_RSS_WEBBRIDGE_BIN="$WEBBRIDGE_BIN"
fi

# 抓取和 WebSub 通知完成即退出，不再等待阅读器同步。
LOCAL_RSS_SCHEDULED="$scheduled" "$PYTHON" "$SCRIPT_DIR/rss.py" "$@"
ec=$?

# 退出码 1 表示部分源失败，其余源已经完成，也计入定时去重。
if [ "$scheduled" -eq 1 ] && { [ "$ec" -eq 0 ] || [ "$ec" -eq 1 ]; }; then
  printf '%s\n%s\n' "$$" "$(date +%s)" >&9 || exit 1
fi
exit "$ec"
