#!/bin/bash
# macOS 用发送应用的图标绘制横幅左侧。单独安装副本，不改 Homebrew 或 NNW。
set -euo pipefail

prefix="$(brew --prefix terminal-notifier)"
icon="/Applications/NetNewsWire.app/Contents/Resources/AppIcon.icns"
dest="$HOME/Applications/Local RSS.app"
if [[ -e "$dest" || -L "$dest" ]]; then
  echo "未覆盖已有应用：$dest" >&2
  exit 1
fi
mkdir -p "$HOME/Applications"
tmp="$(mktemp -d "$HOME/Applications/.local-rss.XXXXXXXX")"
trap 'rm -rf "$tmp"' EXIT
app="$tmp/Local RSS.app"
cp -R "$prefix/terminal-notifier.app" "$app"
cp "$prefix/LICENSE.md" "$app/Contents/Resources/"
cp "$icon" "$app/Contents/Resources/AppIcon.icns"
plist="$app/Contents/Info.plist"
plutil -replace CFBundleIconFile -string AppIcon "$plist"
plutil -replace CFBundleName -string "Local RSS" "$plist"
plutil -replace CFBundleIdentifier -string com.localrss.notifier "$plist"
codesign --force --sign - "$app"
codesign --verify --strict "$app"
mv "$app" "$dest"
# 首次发送前先让系统登记应用名和图标。
register=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
if [[ -x "$register" ]]; then "$register" -f "$dest"; fi
echo "已安装 $dest"
