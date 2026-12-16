#!/usr/bin/env bash
# Live view of multi-agent development progress. Each agent appends to .agent-logs/<NN>-<name>.log
cd "$(dirname "$0")/.." || exit 1
mkdir -p .agent-logs
echo "Watching .agent-logs/ (Ctrl+C to stop)"
exec tail -n 50 -F .agent-logs/*.log 2>/dev/null
