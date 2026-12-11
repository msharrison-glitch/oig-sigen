#!/bin/sh
# Run as root: sudo sh install-dashboard-service.sh
# Puts the dashboard under systemd (Restart=always), like oig-sigen.service.
# Safe to re-run: it re-renders the unit and restarts the service.
#
# Once the unit is enabled, the two older launchers change behaviour:
#   restart-dashboard.sh  REFUSES (it would leave two copies fighting for 8099)
#   dashboard-start.sh    skips starting the server; it still sets up
#                         Tailscale Serve, so keep its Boot-up task
#
# Works out this NAS's interpreter, user and directory rather than assuming
# admin/python3.9, exactly as install-service.sh does for the agent.
set -e
[ "$(id -u)" = "0" ] || { echo "must run as root" >&2; exit 1; }

# HERE is where this script and its template live; SRC is the project root.
# On the NAS they coincide (files are copied flat); in a checkout this sits in
# deploy/synology. Same logic as install-service.sh.
HERE=$(cd "$(dirname "$0")" && pwd)
if [ -f "$HERE/dashboard.py" ]; then
    SRC="$HERE"
elif [ -f "$HERE/../../dashboard.py" ]; then
    SRC=$(cd "$HERE/../.." && pwd)
else
    echo "cannot find dashboard.py from $HERE" >&2
    exit 1
fi
[ -f "$HERE/oig-dashboard.service.in" ] || {
    echo "oig-dashboard.service.in missing beside $0 -- copy BOTH files" >&2
    exit 1
}

RUN_USER=$(stat -c %U "$SRC" 2>/dev/null || echo admin)

# 192.168.2.16 (Kitchen) is deliberately absent: it stopped answering 2026-10
# and is not worth the 6 s timeout it adds to every cold page load.
SHELLYS="192.168.2.43 192.168.2.149 192.168.2.158 192.168.2.191"

# Optional per-NAS overrides: PY, RUN_USER, SHELLYS. Gitignored like agent.conf.
[ -f "$SRC/dashboard.conf" ] && . "$SRC/dashboard.conf"

find_python() {
    for c in /usr/local/bin/python3.13 /usr/local/bin/python3.12 \
             /usr/local/bin/python3.11 /usr/local/bin/python3.10 \
             /usr/local/bin/python3.9 /usr/local/bin/python3 /usr/bin/python3; do
        [ -x "$c" ] || continue
        if "$c" -c 'import zoneinfo, sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
            echo "$c"; return 0
        fi
    done
    return 1
}
if [ -z "$PY" ]; then
    PY=$(find_python) || {
        echo "no Python 3.9+ with zoneinfo found; set PY= in $SRC/dashboard.conf" >&2
        exit 1
    }
fi

SHELLY_ARGS=""
for host in $SHELLYS; do SHELLY_ARGS="$SHELLY_ARGS --shelly $host"; done

# --- stop any hand-started copy, and WAIT for it, or it still holds 8099 ----
# Skip systemd's own copy (on a re-run): `systemctl restart` handles that one.
MAINPID=$(systemctl show oig-dashboard -p MainPID 2>/dev/null | cut -d= -f2)
dashboard_pids() {
    for p in /proc/[0-9]*; do
        [ -r "$p/cmdline" ] || continue
        tr '\0' ' ' < "$p/cmdline" 2>/dev/null | grep -q 'dashboard\.py --serve' || continue
        case "$(readlink "$p/exe" 2>/dev/null)" in *python*) ;; *) continue ;; esac
        [ "${p##*/}" = "$MAINPID" ] && continue
        echo "${p##*/}"
    done
}
PIDS=$(dashboard_pids)
if [ -n "$PIDS" ]; then
    echo "stopping hand-started dashboard: $PIDS"
    kill $PIDS 2>/dev/null || true
    # A cold page load can sit in an 11 s history parse; allow 20 s, then KILL.
    i=0
    while [ -n "$(dashboard_pids)" ] && [ $i -lt 20 ]; do sleep 1; i=$((i + 1)); done
    LEFT=$(dashboard_pids)
    if [ -n "$LEFT" ]; then
        echo "still running after 20 s, sending SIGKILL: $LEFT"
        kill -9 $LEFT 2>/dev/null || true
        sleep 1
    fi
fi

# --- render, install, enable, start ----------------------------------------
RENDERED="$SRC/.oig-dashboard.service.rendered"
sed -e "s|@PY@|$PY|g" -e "s|@USER@|$RUN_USER|g" \
    -e "s|@DIR@|$SRC|g" -e "s|@SHELLY_ARGS@|$SHELLY_ARGS|g" \
    "$HERE/oig-dashboard.service.in" > "$RENDERED"
install -m 644 "$RENDERED" /etc/systemd/system/oig-dashboard.service
systemctl daemon-reload
# No `|| true`: a unit that will not come back after a reboot must say so now.
systemctl enable oig-dashboard
systemctl is-enabled oig-dashboard >/dev/null 2>&1 || {
    echo "FAILED: oig-dashboard is not enabled and will not survive a reboot" >&2
    exit 1
}
systemctl reset-failed oig-dashboard 2>/dev/null || true
systemctl restart oig-dashboard
sleep 5
echo "python $PY, user $RUN_USER, dir $SRC"
systemctl status oig-dashboard --no-pager | head -8 || true
if ! systemctl is-active --quiet oig-dashboard; then
    echo "FAILED: oig-dashboard is not running -- see $SRC/dashboard.log" >&2
    exit 1
fi
