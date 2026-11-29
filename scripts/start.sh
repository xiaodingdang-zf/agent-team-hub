#!/bin/zsh
# 安装并启动后台服务（macOS launchd）。可用环境变量：AGENT_HUB_LABEL、AGENT_HUB_PORT
set -euo pipefail
ROOT="${0:A:h:h}"
LABEL="${AGENT_HUB_LABEL:-com.agent-team-hub}"
PORT="${AGENT_HUB_PORT:-8787}"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
PY="$ROOT/.venv/bin/python"
if [[ ! -x "$PY" ]]; then python3 -m venv "$ROOT/.venv"; fi
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { print -u2 "需要 Python 3.11 或更新版本"; exit 1; }
mkdir -p "$HOME/Library/LaunchAgents" "$ROOT/logs"
TMP=$(mktemp)
# 记下当前终端的 PATH，后台服务才能找到 claude / codex / agy 等命令行工具
sed -e "s|__LABEL__|$LABEL|g" -e "s|__ROOT__|$ROOT|g" -e "s|__PY__|$PY|g" -e "s|__PORT__|$PORT|g" -e "s|__PATH__|$PATH|g" \
  "$ROOT/launchd/agent-team-hub.plist.template" > "$TMP"
if [[ -e "$DEST" ]] && ! cmp -s "$TMP" "$DEST"; then
  rm -f "$TMP"
  print -u2 "$DEST 已存在且内容不同：先运行 scripts/stop.sh 并检查后再装。"
  exit 1
fi
if [[ ! -e "$DEST" ]]; then cp "$TMP" "$DEST"; fi
rm -f "$TMP"
plutil -lint "$DEST" >/dev/null
launchctl bootstrap "gui/$(id -u)" "$DEST" 2>/dev/null || launchctl kickstart -k "gui/$(id -u)/$LABEL"
print "已启动：http://127.0.0.1:$PORT"
