#!/usr/bin/env bash
# 常驻一个只读 HTTP 服务，把 output/ 里的 RSS 暴露给阅读器。
#
# 端口/绑定地址用环境变量覆盖（pm2 在 ecosystem.config.js 里设）：
#   PORT  默认 8666
#   HOST  默认 127.0.0.1（只本机可访问；想让手机/平板订阅就改成 0.0.0.0）
#
# 输出目录里的 XML 是每次抓取时覆盖重写的，这里直接读同一个目录，
# 所以刷新后订阅者拿到的是最新内容，不需要重启这个服务。

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# cron/launchd/pm2 的 PATH 极简，python3 可能找不到
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"

# 保持调用方工作目录，RSS_OUTPUT_DIR 可传相对路径。让 PM2 直接管理服务进程。
exec "${PYTHON:-python3}" -u "$SCRIPT_DIR/localrss/serve.py" "$@"
