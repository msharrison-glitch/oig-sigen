#!/bin/sh
# One battery-alert check (battery_alert.py). Run every 5 minutes from DSM's
# Task Scheduler, as root -- see README.md "Battery alerts" for why root.
# Read-only towards the plant: it reads observe.log and may POST to ntfy.
HERE=$(cd "$(dirname "$0")" && pwd)
if [ -f "$HERE/battery_alert.py" ]; then
    SRC="$HERE"
elif [ -f "$HERE/../../battery_alert.py" ]; then
    SRC=$(cd "$HERE/../.." && pwd)
else
    echo "battery-alert: cannot find battery_alert.py from $HERE" >&2
    exit 1
fi
LOG="$SRC/battery-alert.log"
OWNER=$(stat -c %U "$SRC" 2>/dev/null || echo admin)

PY=
for c in /usr/local/bin/python3.13 /usr/local/bin/python3.12 \
         /usr/local/bin/python3.11 /usr/local/bin/python3.10 \
         /usr/local/bin/python3.9 /usr/bin/python3; do
    [ -x "$c" ] && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null \
        && { PY=$c; break; }
done
[ -n "$PY" ] || { echo "$(date): no Python 3.9+" >> "$LOG"; exit 0; }

cd "$SRC" || exit 0
"$PY" battery_alert.py >> "$LOG" 2>&1

# Diagnostic only; keep it small.
if [ "$(wc -l < "$LOG")" -gt 3000 ]; then
    tail -1000 "$LOG" > "$LOG.trim" && mv "$LOG.trim" "$LOG"
fi
[ "$(id -u)" = "0" ] && chown "$OWNER" "$LOG" "$SRC/.battery-alert.json" 2>/dev/null
exit 0
