#!/bin/bash
# Supervisor for the PAPER bot: restarts it after a crash, backs off on fast crashes.
# Never uses a key or .env; the bot config has no wallet.
D=/workspace/chainstack-paper
R=/workspace/chainstack-pumpfun
echo $$ > $D/supervisor.pid
exec 9>$D/supervisor.lock; flock -n 9 || exit 0
cd $R || exit 1
DELAY=5
while true; do
  START=$(date +%s)
  echo "$(date -Is) starting paper bot" >> $D/supervisor.log
  $R/.venv/bin/pump_bot --config paper/paper-graduated.yaml >> $D/run.log 2>&1 9>&- &
  echo $! > $D/bot.pid
  wait $!
  RC=$?
  UP=$(( $(date +%s) - START ))
  echo "$(date -Is) paper bot exited rc=$RC after ${UP}s" >> $D/supervisor.log
  if [ $UP -lt 60 ]; then DELAY=$(( DELAY*2 > 120 ? 120 : DELAY*2 )); else DELAY=5; fi
  sleep $DELAY
done
