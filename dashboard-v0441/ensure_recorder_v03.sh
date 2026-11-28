#!/usr/bin/env bash
# Start the locked v0.3 recording UI without editing the original code.
set -Eeuo pipefail
ROOT="$HOME/daikin-data-logger/DAIKIN_MPU_DHT_WiFi_TCP_v01"
SRC="$HOME/DAIKIN_RealTime_Dashboard_v03/dashboard/daikin_dashboard.py"
PY="$HOME/daikin-data-logger/.venv/bin/python"
LOGROOT="$HOME/daikin-v04_4_1/logs/services"
mkdir -p "$LOGROOT"

port_ready() { ss -ltn | grep -Eq ':8050[[:space:]]'; }
if port_ready;then
  echo 'Recorder port 8050 is already listening; no duplicate launched.'
  exit 0
fi
if [[ ! -d "$ROOT" || ! -f "$SRC" || ! -x "$PY" ]];then
  echo 'Recorder prerequisites missing:' >&2
  for p in "$ROOT" "$SRC" "$PY";do
    [[ -e "$p" ]] && echo "OK  $p" >&2 || echo "MISSING  $p" >&2
  done
  exit 2
fi
cd "$ROOT"
nohup "$PY" -u "$SRC" --root "$ROOT" --host 0.0.0.0 --port 8050 \
  > "$LOGROOT/recorder_v03.log" 2>&1 < /dev/null &
pid=$!
for i in {1..20};do
  if port_ready;then
    echo "Original v0.3 recorder listening on :8050 (PID $pid)"
    exit 0
  fi
  if ! kill -0 "$pid" 2>/dev/null;then break;fi
  sleep 0.5
done
echo 'Could not start v0.3 recorder; review last 35 log lines:' >&2
tail -n 35 "$LOGROOT/recorder_v03.log" >&2
exit 3
