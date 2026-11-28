# DAIKIN v0.4.4.1 - PSD, timestamps and v0.3 controls availability patch

**Runs separately on Raspberry Pi 4 port 8055. Does not overwrite v0.4.4 port 8054.**

## Scope

1. **PSD / FFT:** Fixed the `float_value or np.nan` bug, which converted legitimate `0.0 g` readings into NaN. Adds 100 Hz (estimated) Welch PSD for X, Y, Z and magnitude (selectable). Assesses the ESP32 sample timestamps, checks for run restarts and discontinuities, and selects a contiguous sample segment for frequency analysis. **The 24 Hz reference is a candidate, not proof of a beam mode.** Preserves full raw acceleration.
2. **Session export timestamp parser:** Tolerates isolated malformed `recv_utc` cells while maintaining a minimum of 95% plausible readings. Enforces timezone-aware UTC session windows, counts excluded timestamps in the manifest, checks for implausible durations and provides meaningful errors. Source files remain byte-for-byte unchanged. Does not fabricate missing timestamps.
3. **Recording controls:** The original v0.3 recorder is a different service on port 8050; screenshots show connection refusal because nothing is listening. Installation attempts to start it with the known original code and Python environment using `ensure_recorder_v03.sh`. The control link on port 8055 points to `/v0441/recorder` and redirects to the current LAN host at port 8050 only while that service is reachable; otherwise it shows a local diagnostic page. This is a **service availability repair**, not a change to the locked v0.3 recording logic.
4. **Locked baseline:** Before deploying, the installer backs up the **actual installed v0.4.4 sources/tests/README** to `~/daikin-backups/DAIKIN_v0.4.4_LOCKED_<stamp>.tar.gz` and creates a SHA256 digest. The original downloaded v0.4.4 source ZIP has also been preserved separately. No firmware, calibration data, original recordings or older dashboard code are modified.
5. **Other telemetry:** MapLibre online GPS, camera, BME280 temperature and RH, Pitot airspeed, live BME280 decoder, and on-demand fixed-fixed strain estimate are retained. Strain estimation remains unvalidated.

## Install (no active recording)

From Windows PowerShell, after saving the patch to your Downloads folder:

```powershell
scp "$env:USERPROFILE\Downloads\DAIKIN_v04_4_1_PATCH.zip" daikin@172.20.10.2:/home/daikin/
ssh daikin@172.20.10.2
```

On Pi 4 SSH:

```bash
cd ~
unzip -o DAIKIN_v04_4_1_PATCH.zip
bash DAIKIN_v04_4_1_PATCH/install_on_pi4.sh
~/daikin-v04_4_1/start_v0441.sh
```

Open **http://172.20.10.2:8055/** (assuming hotspot IPs unchanged). Click **Open recording controls (v0.3)**, which redirects to port 8050 when the original service is active.

If recorder controls show offline, run **only on Pi 4 SSH**:

```bash
bash ~/daikin-v04_4_1/ensure_recorder_v03.sh
ss -ltnp | grep -E ':(8050|8055)\b'
```

`ensure_recorder_v03.sh` does not kill existing processes and never changes original source. It starts the original UI on demand, not automatically at every boot. Re-run it after powering the Pi back on if 8050 is offline. The old UI can still throw the known legacy `DHT11` NoneType exception after startup, which is a **separate original v0.3 display bug**. The pre-existing read-only checker is included; optional repair requires an explicit second step:

```bash
python ~/daikin-v04_4_1/pi4/check_legacy_dht_ui.py
# ONLY if you elect to change the original v0.3 UI after making a backup:
# python ~/daikin-v04_4_1/pi4/check_legacy_dht_ui.py --apply
```

## Verification

```bash
curl -s http://127.0.0.1:8055/v0441/healthz
curl -s http://127.0.0.1:8055/v0441/recorder-health
ss -ltnp | grep -E ':(8050|8054|8055)\b'
ls -lh ~/daikin-backups/DAIKIN_v0.4.4_LOCKED_*.tar.gz | tail -n 1
tail -n 30 ~/daikin-v04_4_1/logs/services/dashboard_v0441.log
```

If the prior export again shows a timestamp error, inspect **without editing data**:

```bash
cd ~/daikin-v04_4_1
~/daikin-v04_2/.venv/bin/python - <<'PY'
from pathlib import Path
import sys
sys.path.insert(0,str(Path.home()/'daikin-v04_4_1/pi4'))
from session_export_v0441 import session_time_details
runs=Path.home()/'daikin-data-logger/DAIKIN_MPU_DHT_WiFi_TCP_v01/logs/real_sensor_tcp_runs'
run=max((p for p in runs.glob('real_tcp_*') if p.is_dir()),key=lambda p:p.stat().st_mtime)
try: print('RUN',run.name,'UTC_WINDOW_TOTAL_INVALID',session_time_details(run))
except Exception as exc: print('TIMESTAMP_DIAGNOSTIC',type(exc).__name__,exc)
PY
```

**Important:** Existing v0.4.4 exporter files remain under `~/daikin-v04_4/exports`. v0.4.4.1 exports to `~/daikin-v04_4_1/exports`, using `DAIKIN_unified_v0441_<session>.zip`. Only newly generated archives use the v0.4.4.1 schema. Do **not** run both dashboard exporters during a long recording if resources are constrained. After validating 8055, stop only the old 8054 dashboard **by its verified PID** (or close the old dashboard if it is not running); do not stop the original 8050 recorder, GPS/Pitot collectors or Pi5 camera.

## Validation limitations

13 automated tests and the previous 6,042-row acceleration file confirm that the revised PSD displays all four traces and resolves a peak near 24 Hz. Timestamp parsing is verified on the previously saved sample session and on deliberately corrupted synthetic rows. These tests do **not** prove that the unuploaded new session is recoverable, that the Raspberry Pi services successfully start, or that the new MP4 overlaps the acquisition window. Check a real completed session and `unzip -t` its archive before locking this patched release.
