#!/usr/bin/env bash
# Read-only Pi 5 diagnostics (does not stop services).
set -u
printf '\n=== Computer ===\n'
hostname; hostname -I; date -u
printf '\n=== MediaMTX service ===\n'
systemctl is-active daikin-camera.service || true
systemctl is-enabled daikin-camera.service || true
printf '\n=== Listen ports ===\n'
ss -ltn | grep -E '(:8554|:8888|:8889)\b' || true
printf '\n=== Camera status from service logs ===\n'
journalctl -u daikin-camera.service --no-pager -n 35 || true
printf '\n=== Latest recordings ===\n'
find /home/daikin/daikin-camera/recordings -type f -name '*.mp4' -printf '%TY-%Tm-%TdT%TH:%TM:%TS %s bytes %p\n' 2>/dev/null | sort | tail -10 || true
printf '\n=== Filesystem usage ===\n'
df -h /home/daikin/daikin-camera || true
printf '\nTo test camera with rpicam-hello, STOP MediaMTX first, then restart it.\n'
