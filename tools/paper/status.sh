#!/bin/bash
# Paper bot status. Prints no secrets.
D=/workspace/chainstack-paper
SP=$(cat $D/supervisor.pid 2>/dev/null); WP=$(cat $D/bot.pid 2>/dev/null)
alive(){ [ -n "$1" ] && kill -0 "$1" 2>/dev/null && echo "alive" || echo "DEAD"; }
echo "started: $(cat $D/started_at.txt 2>/dev/null)   now: $(date -Is)"
echo "supervisor pid=${SP:-none} $(alive "$SP")"
echo "bot        pid=${WP:-none} $(alive "$WP")"
python3 $D/summary.py
echo "--- last log lines"
tail -n 6 $D/run.log 2>/dev/null | cut -c1-220
