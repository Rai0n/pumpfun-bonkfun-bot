#!/bin/bash
# Stop supervisor and bot. State (state.json, trades.jsonl) is kept; start.sh resumes open paper positions.
D=/workspace/chainstack-paper
P=$(cat $D/supervisor.pid 2>/dev/null)
[ -n "$P" ] && kill "$P" 2>/dev/null && echo "stopped supervisor $P" || echo "supervisor not running"
W=$(cat $D/bot.pid 2>/dev/null); [ -n "$W" ] && kill "$W" 2>/dev/null && echo "stopped bot $W"
for i in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$W" 2>/dev/null || break; sleep 1; done
