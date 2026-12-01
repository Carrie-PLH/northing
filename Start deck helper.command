#!/bin/bash
# Northing — starts the deck builder's helper so Generate / Save this board in
# the deck builder make the video right from the page (no other double-clicks).
# You only need this if the helper isn't set to start at login. To make it start
# at login, run:  bash scripts/install-deck-helper.sh

PROJECT="$HOME/Projects/Northing"
cd "$PROJECT" 2>/dev/null || { echo "Can't find $PROJECT"; read -n 1 -s; exit 1; }

if curl -s -m 1 http://127.0.0.1:8917/api/ping >/dev/null 2>&1; then
  echo "The deck helper is already running. Reload the deck builder page and you're set."
else
  nohup python3 scripts/deck-server.py >/tmp/northing-deck-helper.log 2>&1 &
  sleep 1
  echo "Deck helper started. Reload the deck builder page and you're set."
fi
sleep 2
