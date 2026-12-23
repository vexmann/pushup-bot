#!/usr/bin/env bash
# Keeps the bot running: restarts it whenever it crashes or the watchdog stops it.
cd "$(dirname "$0")"
command -v termux-wake-lock >/dev/null && termux-wake-lock
while true; do
    .venv/bin/python bot.py
    echo "$(date '+%F %T') bot stopped (exit code $?), restarting in 10s"
    sleep 10
done
