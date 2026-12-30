#!/bin/bash
# Raspberry Pi, щохвилини з cron: каже боту «світло є», а на його прохання передає сторінку з графіком.
# Адреса бота й ключ лежать у ~/.svitlo.curl (див. README).
answer=$(curl -K ~/.svitlo.curl -d "uptime=$(cut -d. -f1 /proc/uptime)")
if [ "$answer" = "ok, schedule" ]; then
  curl -fsS --compressed -m 30 -A svitlo-bot https://svitlo.live/podilsk | gzip |
    curl -K ~/.svitlo.curl -H "Content-Type: text/html" -H "Content-Encoding: gzip" --data-binary @-
else
  echo "$answer"
fi
