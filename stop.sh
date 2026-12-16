#!/bin/zsh
# 停止模型可用性看板（会同时卸载 LaunchAgent；重新启用见 README）
cd "$(dirname "$0")"
LABEL="com.local.model-availability"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ -f "$PLIST" ]] && launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  echo "已停止并卸载 LaunchAgent（重新加载：launchctl bootstrap gui/$(id -u) \"$PLIST\"）"
  exit 0
fi

if [[ -f server.pid ]] && kill -0 "$(cat server.pid)" 2>/dev/null; then
  kill "$(cat server.pid)"
  rm -f server.pid
  echo "已停止"
else
  rm -f server.pid
  echo "未在运行"
fi
