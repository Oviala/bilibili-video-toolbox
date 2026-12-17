#!/bin/sh
# 双击本文件即可在 macOS 上启动 B 站视频工具箱
cd "$(dirname "$0")" || exit 1
URL="http://127.0.0.1:${BILI_TOOL_PORT:-8787}/"

open_url() {
  # 本机上系统 `open URL` 不会把网址送到 Chrome；显式让 Chrome 打开更可靠。
  if [ -d "/Applications/Google Chrome.app" ] && command -v osascript >/dev/null 2>&1; then
    if osascript -e "tell application \"Google Chrome\" to open location \"${URL}\"" >/dev/null 2>&1; then
      return 0
    fi
  fi
  open "${URL}" >/dev/null 2>&1
}

if [ "$#" -eq 0 ] && curl -fsS --max-time 1 "${URL}api/health" >/dev/null 2>&1; then
  echo "B 站视频工具箱已在运行，直接打开 ${URL}"
  open_url
  exit 0
fi
exec python3 server.py --open "$@"
