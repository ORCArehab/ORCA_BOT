#!/usr/bin/env bash
# 3x3 tmux grid: lead + 8 agents, each pane tails one log in .agent-logs/
cd "$(dirname "$0")/.." || exit 1
S=orca-agents
LOGS=(00-lead 01-backend 02-workspace 03-database 04-ai 05-notifications 06-security 07-infra 08-qa)
for l in "${LOGS[@]}"; do touch ".agent-logs/$l.log"; done
tmux kill-session -t "$S" 2>/dev/null
tmux new-session -d -s "$S" -x 240 -y 70
tmux set -t "$S" pane-border-status top
tmux set -t "$S" pane-border-format " #{pane_title} "
tmux set -t "$S" mouse on
# build 3 rows, then split each into 3 columns
tmux split-window -v -t "$S:0.0"; tmux split-window -v -t "$S:0.1"
tmux select-layout -t "$S" even-vertical
for row in 2 1 0; do
  tmux split-window -h -t "$S:0.$row"; tmux split-window -h -t "$S:0.$row"
done
tmux select-layout -t "$S" tiled
i=0
for p in $(tmux list-panes -t "$S" -F '#{pane_index}'); do
  l=${LOGS[$i]}
  tmux select-pane -t "$S:0.$p" -T "$l"
  tmux send-keys -t "$S:0.$p" "clear; tail -n 200 -F .agent-logs/$l.log" C-m
  i=$((i+1))
done
tmux select-pane -t "$S:0.0"
