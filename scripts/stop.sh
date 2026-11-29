#!/bin/zsh
# 停止后台服务（不删除数据库、任务记录和 plist）
set -euo pipefail
LABEL="${AGENT_HUB_LABEL:-com.agent-team-hub}"
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/$LABEL.plist"
