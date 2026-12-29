#!/bin/bash
# 独立于 Mac 的工作归档副本。校验通过后才替换上一份，失败时下轮重试。
set -euo pipefail
umask 077
cd "$HOME/local_rss/archive"
backup="$HOME/.local/share/local-rss-backup"
mkdir -p "$backup/mac"
exec 9>"$backup/backup.lock"
flock -n 9 || exit 0
target="$backup/latest.tar.gz"
if [[ -s "$target" ]]; then
  age=$(( $(date +%s) - $(stat -c %Y "$target") ))
  if (( age >= 0 && age < 21600 )); then exit 0; fi
fi
shopt -s nullglob
files=(*.jsonl *.jsonl.gz *.jsonl.rotating *.jsonl.gz.rotating)
(( ${#files[@]} > 0 )) || { echo "归档目录为空，保留上次备份" >&2; exit 1; }
for path in bilibili-history/{history.json,history.csv,status.json}; do
  if [[ -f "$path" ]]; then files+=("$path"); fi
done
tmp=$(mktemp "$backup/.archive.XXXXXXXX")
trap 'rm -f "$tmp"' EXIT
tar -czf "$tmp" -- "${files[@]}"
gzip -t "$tmp"
tar -dzf "$tmp" -- "${files[@]}"
mv -f "$tmp" "$target"
echo "[归档] 服务器已备份 ${#files[@]} 个文件"
