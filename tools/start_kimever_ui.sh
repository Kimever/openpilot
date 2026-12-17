#!/usr/bin/env bash
# Start the Kimever web toggle UI in the background.
#
# The openpilot process manager already starts it on every boot (system/manager/
# process_config.py), so on a normal device you never need this script. Use it
# when you want to start the page right now without rebooting, or when you run
# openpilot from a tree where the manager entry is missing.
#
#   tools/start_kimever_ui.sh              # start on port 8099, log to /data/kimever
#   KIMEVER_UI_PORT=8123 tools/start_kimever_ui.sh
#
# Stop it with:  tools/start_kimever_ui.sh stop
set -u

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${KIMEVER_UI_PORT:-8099}"
LOG="${KIMEVER_UI_LOG:-/data/kimever/web_ui.log}"
PIDFILE="${KIMEVER_UI_PID:-/data/kimever/web_ui.pid}"
PY="${PYTHON:-python3}"

health() {
  "$PY" - "$PORT" <<'PY' >/dev/null 2>&1
import sys, urllib.request
port = sys.argv[1]
with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
    sys.exit(0 if r.status == 200 else 1)
PY
}

stop_it() {
  if [ -f "$PIDFILE" ]; then
    pid="$(cat "$PIDFILE" 2>/dev/null || true)"
    if [ -n "${pid}" ] && kill "$pid" 2>/dev/null; then
      echo "stopped pid ${pid}"
    fi
    rm -f "$PIDFILE"
  else
    echo "no pid file at ${PIDFILE}"
  fi
}

if [ "${1:-}" = "stop" ]; then
  stop_it
  exit 0
fi

if health; then
  echo "already running: http://<device-ip>:${PORT}"
  exit 0
fi

mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
cd "$REPO_DIR" || exit 1

nohup "$PY" tools/kimever_web_ui.py --port "$PORT" >>"$LOG" 2>&1 &
echo $! >"$PIDFILE"

for _ in 1 2 3 4 5 6 7 8 9 10; do
  sleep 0.5
  if health; then
    echo "started (pid $(cat "$PIDFILE")): http://<device-ip>:${PORT}"
    echo "log: ${LOG}"
    exit 0
  fi
done

echo "failed to start, last lines of ${LOG}:"
tail -20 "$LOG" 2>/dev/null
exit 1
