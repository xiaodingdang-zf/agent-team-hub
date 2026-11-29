#!/bin/zsh
# 改完代码后重启后台服务
set -euo pipefail
LABEL="${AGENT_HUB_LABEL:-com.agent-team-hub}"
launchctl kickstart -k "gui/$(id -u)/$LABEL"
print "已重启 $LABEL"
