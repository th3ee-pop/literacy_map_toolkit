#!/bin/bash
# 把 DeepSeek 密钥写进 /etc/literacy-map.env 并重启服务。在服务器上以 root 运行：
#   ssh -t 服务器 literacy-map-setkey
# 密钥不回显，不出现在命令行参数和日志里；直接回车 = 清空密钥（线上 AI 解读随之关闭）。
set -euo pipefail
F=${1:-/etc/literacy-map.env}
[ -f "$F" ] || { echo "找不到 $F"; exit 1; }
umask 077
read -rsp "DeepSeek 密钥（输入不显示；直接回车 = 清空并关闭）: " K
echo
case "$K" in
  *[!A-Za-z0-9_.-]*) echo "密钥里有不该出现的字符（空格、引号等），没有改动。"; exit 1 ;;
esac
T=$(mktemp "$F.XXXXXX")
trap 'rm -f "$T"' EXIT
grep -v '^DEEPSEEK_API_KEY=' "$F" > "$T" || true
printf 'DEEPSEEK_API_KEY=%s\n' "$K" >> "$T"
chmod 600 "$T"
mv "$T" "$F"
trap - EXIT
echo "已写入（长度 ${#K}）。"
if [ "$F" = /etc/literacy-map.env ]; then
  systemctl restart literacy-map
  sleep 2
  echo "服务状态：$(systemctl is-active literacy-map)；$(curl -s -m 5 -H 'Host: '"$(grep -m1 '^PUBLIC_ORIGIN=' "$F" | sed 's|^PUBLIC_ORIGIN=https\{0,1\}://||; s|[,/].*||')" http://127.0.0.1:8792/api/status)"
fi
