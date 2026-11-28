#!/usr/bin/env bash
# Non-destructive side-by-side patch. Preserve v0.4.4 and original recorder.
set -Eeuo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
PREV="$HOME/daikin-v04_4"
DEST="$HOME/daikin-v04_4_1"
BASE="$HOME/daikin-v04_2"
BK="$HOME/daikin-backups"
PY="$BASE/.venv/bin/python"
RUNS="$HOME/daikin-data-logger/DAIKIN_MPU_DHT_WiFi_TCP_v01/logs/real_sensor_tcp_runs"
if [[ ! -f "$PREV/pi4/dashboard_v044.py" || ! -x "$PY" ]];then
  echo 'ERROR: Installed v0.4.4 dashboard and v0.4.2 Python environment are required.' >&2
  exit 1
fi
ACTIVE=$(find "$RUNS" -mindepth 1 -maxdepth 1 -type d -name 'real_tcp_*' -printf '%T@ %p\n' 2>/dev/null | sort -nr | head -n1 | cut -d' ' -f2- || true)
if [[ -n "$ACTIVE" && ! -f "$ACTIVE/summary.json" ]];then
  echo "ERROR: Recorder appears active or unfinished ($ACTIVE). Stop/save it before installing." >&2
  exit 2
fi
mkdir -p "$BK" "$DEST/pi4" "$DEST/tests" "$DEST/exports" "$DEST/logs/services"
STAMP=$(date +%Y%m%d_%H%M%S)
# Lock a snapshot of the actual installed candidate, not merely the downloaded ZIP.
BASELINE="$BK/DAIKIN_v0.4.4_LOCKED_${STAMP}.tar.gz"
tar -czf "$BASELINE" -C "$HOME" daikin-v04_4/pi4 daikin-v04_4/tests daikin-v04_4/README.md
sha256sum "$BASELINE" > "${BASELINE}.sha256"
echo "Locked installed v0.4.4 snapshot: $BASELINE"
if [[ -f "$DEST/pi4/dashboard_v0441.py" ]];then
  BACKUP="$BK/DAIKIN_v0.4.4.1_PREVIOUS_${STAMP}.tar.gz"
  tar -czf "$BACKUP" -C "$DEST" pi4 tests
  sha256sum "$BACKUP" > "${BACKUP}.sha256"
  echo "Previous v0.4.4.1 patch backed up: $BACKUP"
fi
cp "$SRC"/pi4/*.py "$DEST/pi4/"
cp "$SRC"/tests/*.py "$DEST/tests/"
cp "$SRC/README.md" "$DEST/README.md"
cp "$SRC/ensure_recorder_v03.sh" "$DEST/ensure_recorder_v03.sh"
chmod +x "$DEST/ensure_recorder_v03.sh"
# Use the Pi4's field-tested ESP32 A wire decoder; do not change ESP32 firmware.
cp "$BASE/pi4/decode_esp32_a_wire.py" "$DEST/pi4/decode_esp32_a_wire.py"
"$PY" -m compileall -q "$DEST/pi4"
"$PY" -m pytest -q "$DEST/tests"
"$PY" "$DEST/pi4/dashboard_v0441.py" --help >/dev/null
cat > "$DEST/start_v0441.sh" <<'START'
#!/usr/bin/env bash
set -Eeuo pipefail
ROOT="$HOME/daikin-v04_4_1"
PY="$HOME/daikin-v04_2/.venv/bin/python"
if ss -ltn | grep -Eq ':8055[[:space:]]';then
  echo 'Port 8055 already listening; do not launch another dashboard.'
  exit 2
fi
mkdir -p "$ROOT/logs/services"
cd "$ROOT"
nohup "$PY" -u pi4/dashboard_v0441.py \
 --host 0.0.0.0 --port 8055 \
 --pitot-csv "$HOME/daikin-v04_2/logs/node_b/pitot.csv" \
 --gps-csv "$HOME/daikin-v04_2/logs/node_a/gps.csv" \
 > "$ROOT/logs/services/dashboard_v0441.log" 2>&1 < /dev/null &
PID=$!
sleep 3
if ! kill -0 "$PID" 2>/dev/null;then
  echo 'v0.4.4.1 dashboard process exited:' >&2
  tail -n 45 "$ROOT/logs/services/dashboard_v0441.log" >&2
  exit 3
fi
echo "DAIKIN v0.4.4.1 on :8055 PID=$PID"
echo 'Health: curl -s http://127.0.0.1:8055/v0441/healthz'
START
chmod +x "$DEST/start_v0441.sh"
echo 'Preparing recorder port 8050; original v0.3 source remains unchanged.'
if ! bash "$DEST/ensure_recorder_v03.sh";then
  echo 'WARNING: port 8050 could not be started. Recorder link provides diagnostics.' >&2
fi
echo 'Installed v0.4.4.1 to a NEW folder. No existing version was overwritten.'
echo 'Launch with: ~/daikin-v04_4_1/start_v0441.sh'
