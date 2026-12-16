#!/bin/zsh
# 启动模型可用性看板：优先通过 LaunchAgent 启动，未安装时回退为普通后台进程
set -e
cd "$(dirname "$0")"
LABEL="com.local.model-availability"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
HOSTNAME_LOCAL="$(scutil --get LocalHostName 2>/dev/null || hostname -s).local"

if [[ -f "$PLIST" ]] && launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  launchctl kickstart "gui/$(id -u)/$LABEL" 2>/dev/null || true
  echo "已通过 LaunchAgent 启动：http://${HOSTNAME_LOCAL}"
  exit 0
fi

if [[ -f server.pid ]] && kill -0 "$(cat server.pid)" 2>/dev/null; then
  echo "已在运行 (pid $(cat server.pid))：http://${HOSTNAME_LOCAL}:${PORT:-8765}"
  exit 0
fi
nohup python3 app.py >> server.log 2>&1 < /dev/null &
echo $! > server.pid
sleep 1
if kill -0 "$(cat server.pid)" 2>/dev/null; then
  echo "已启动 (pid $(cat server.pid))：http://${HOSTNAME_LOCAL}:${PORT:-8765}"
else
  echo "启动失败，请查看 server.log"
  exit 1
fi
