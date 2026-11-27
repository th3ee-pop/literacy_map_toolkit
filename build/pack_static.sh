#!/usr/bin/env bash
# 把页面打成一份可以直接放到任何静态服务器上的包：dist/
#   - 两个依赖库下载到 dist/vendor/（版本固定），页面改为从同目录加载，不再依赖外部 CDN
#   - 只包含 index.html、data.js 和 vendor/，不含 server.py 和 .env：线上页面不带 AI 解读
#
# 用法：
#   bash build/pack_static.sh                         只打包
#   DEPLOY_TARGET=用户@主机:/目录 bash build/pack_static.sh   打包并上传（rsync，不删除目标目录里的其他文件）
set -euo pipefail
cd "$(dirname "$0")/.."

OUT=dist
CYTO=https://cdnjs.cloudflare.com/ajax/libs/cytoscape/3.28.1/cytoscape.min.js
FG3D=https://cdn.jsdelivr.net/npm/3d-force-graph@1.80.2/dist/3d-force-graph.min.js

mkdir -p "$OUT/vendor"
fetch() { [ -s "$OUT/vendor/$1" ] || curl -fsSL --retry 2 "$2" -o "$OUT/vendor/$1"; }
fetch cytoscape.min.js "$CYTO"
fetch 3d-force-graph.min.js "$FG3D"

sed -e "s#$CYTO#vendor/cytoscape.min.js#" -e "s#$FG3D#vendor/3d-force-graph.min.js#" app/index.html > "$OUT/index.html"
cp app/data.js "$OUT/data.js"

if grep -qE '<script[^>]+src="https?://' "$OUT/index.html"; then
  echo "打包后的页面仍在引用外部脚本，请检查 app/index.html 里的 <script> 地址" >&2
  exit 1
fi
echo "已打包到 $OUT/：$(cd "$OUT" && find . -type f | sort | tr '\n' ' ')"

if [ -n "${DEPLOY_TARGET:-}" ]; then
  chmod 755 "$OUT/vendor" && chmod 644 "$OUT/index.html" "$OUT/data.js" "$OUT"/vendor/*
  rsync -az "$OUT/index.html" "$OUT/data.js" "$OUT/vendor" "$DEPLOY_TARGET/"
  echo "已上传到 $DEPLOY_TARGET"
fi
