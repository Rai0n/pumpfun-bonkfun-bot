#!/bin/bash
# Start (idempotent) the paper bot supervisor.
D=/workspace/chainstack-paper
if flock -n $D/supervisor.lock true 2>/dev/null; then
  [ -f $D/started_at.txt ] || date -Is > $D/started_at.txt
  setsid nohup $D/supervisor.sh >/dev/null 2>&1 < /dev/null &
  sleep 1; echo "started"
else
  echo "already running"
fi
