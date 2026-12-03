#!/usr/bin/env bash
# One-command start for the Eagle Load Board prototype.
#   ./start.sh            run in the foreground  (http://127.0.0.1:8750)
#   ./start.sh --bg       run in the background  (log: data/server.log, pid: data/server.pid)
#   ./start.sh --reset    wipe the demo DB and reseed before starting (combine with --bg)
#   ./start.sh --stop     stop a background server
#   PORT=9000 ./start.sh  use another port
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8750}"; HOST="${HOST:-127.0.0.1}"
BG=0; RESET=0
for a in "$@"; do case "$a" in --bg) BG=1;; --reset) RESET=1;; --stop)
  if [ -f data/server.pid ] && kill -0 "$(cat data/server.pid)" 2>/dev/null; then kill "$(cat data/server.pid)"; rm -f data/server.pid; echo "stopped"; else echo "not running"; fi; exit 0;;
esac; done
if [ ! -d .venv ]; then python3 -m venv .venv; fi
. .venv/bin/activate
if ! python -c "import fastapi, uvicorn, jinja2, itsdangerous, multipart, reportlab" 2>/dev/null; then pip install -q -r requirements.txt; fi
mkdir -p data screenshots
if [ -f data/server.pid ] && kill -0 "$(cat data/server.pid)" 2>/dev/null; then kill "$(cat data/server.pid)"; sleep 1; fi
if [ "$RESET" = 1 ]; then rm -f data/eagle.db data/eagle.db-wal data/eagle.db-shm; echo "demo DB reset"; fi
if [ "$BG" = 1 ]; then
  nohup python -m uvicorn app.main:app --host "$HOST" --port "$PORT" > data/server.log 2>&1 &
  echo $! > data/server.pid
  for i in $(seq 1 30); do curl -fs "http://$HOST:$PORT/api/health" >/dev/null 2>&1 && break; sleep 0.5; done
  echo "Eagle Load Board running at http://$HOST:$PORT  (pid $(cat data/server.pid))"
else
  exec python -m uvicorn app.main:app --host "$HOST" --port "$PORT"
fi
