#!/bin/bash
# 按需登录。通过 SSH 转发 web.sock 连接 noVNC，不在服务器开放 TCP 端口。
set -euo pipefail
umask 077
cd "$HOME/local_rss"
case "${1:-}" in
  zhihu) url=https://www.zhihu.com/signin ;;
  bilibili) url=https://passport.bilibili.com/login ;;
  *) echo "用法：$0 zhihu|bilibili" >&2; exit 2 ;;
esac
profile="$PWD/state/chrome/www.$1.com"
if [[ -L "$profile/SingletonLock" ]]; then
  echo "浏览器配置正在使用，请在本轮刷新结束后重试" >&2
  exit 1
fi
root="$PWD"
cd .display
exec 8>login.lock
flock -n 8 || { echo "已有登录窗口"; exit 1; }
export DISPLAY=:89 XAUTHORITY="$PWD/xauth"
touch "$XAUTHORITY"
xauth add "$DISPLAY" . "$(openssl rand -hex 16)"
workers=()
cleanup() {
  for pid in "${workers[@]}"; do kill "$pid" 2>/dev/null || true; done
  rm -f screen.sock web.sock xauth
}
trap cleanup EXIT
trap 'exit 1' HUP TERM INT
rm -f screen.sock web.sock
usr/bin/Xtigervnc "$DISPLAY" -auth "$XAUTHORITY" -geometry 1260x810 -depth 24 \
  -nolisten tcp -localhost -rfbport -1 -rfbunixpath "$PWD/screen.sock" \
  -SecurityTypes None -AcceptCutText=0 -SendCutText=0 -desktop 'RSS Login' >x.log 2>&1 &
workers+=("$!")
sleep 1
xdpyinfo >/dev/null
LD_LIBRARY_PATH="$PWD/usr/lib/x86_64-linux-gnu" XDG_DATA_DIRS="$PWD/usr/share:/usr/share" \
  usr/bin/openbox --config-file "$PWD/etc/xdg/openbox/rc.xml" >wm.log 2>&1 &
workers+=("$!")
../.venv/bin/websockify --web="$PWD/usr/share/novnc" --file-only \
  --unix-listen="$PWD/web.sock" --unix-target="$PWD/screen.sock" >web.log 2>&1 &
workers+=("$!")
echo "请在 Mac 打开 SSH 转发端口的 /vnc.html?autoconnect=true&resize=scale，登录后关闭远端 Chrome 窗口。"
timeout -k 15 15m "$root/.chrome-release/opt/google/chrome/google-chrome" \
  --no-first-run --no-default-browser-check --start-maximized \
  --user-data-dir="$profile" "$url" >chrome.log 2>&1 &
workers+=("$!")
wait "$!"
