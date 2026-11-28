#!/usr/bin/env bash
# Install on Raspberry Pi 5 as user 'daikin' with camera physically connected.
# Does not reflash OS or erase recorded video. Downloads official MediaMTX binary.
set -euo pipefail

VERSION='v1.21.3'
BASE="https://github.com/bluenviron/mediamtx/releases/download/${VERSION}"
ARCHIVE="mediamtx_${VERSION}_linux_arm64.tar.gz"
SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DEST='/home/daikin/daikin-camera'

if [[ "$(id -un)" != 'daikin' ]]; then
  echo 'ERROR: Run as user daikin (not root), after creating the daikin account.' >&2
  exit 1
fi
if [[ "$(uname -m)" != 'aarch64' ]]; then
  echo 'ERROR: This bundle is for Raspberry Pi OS 64-bit (aarch64).' >&2
  exit 1
fi
for filename in mediamtx.yml daikin-camera.service; do
  [[ -f "${SOURCE_DIR}/${filename}" ]] || { echo "Missing ${filename}" >&2; exit 1; }
done

sudo apt-get update
sudo apt-get install -y curl ca-certificates tar
mkdir -p "${DEST}/recordings/daikin_cam"

TEMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TEMP_DIR}"' EXIT
printf 'Downloading MediaMTX %s ARM64 from official release...\n' "${VERSION}"
curl --fail --location --retry 3 --output "${TEMP_DIR}/${ARCHIVE}" "${BASE}/${ARCHIVE}"
tar -xzf "${TEMP_DIR}/${ARCHIVE}" -C "${TEMP_DIR}"
[[ -f "${TEMP_DIR}/mediamtx" ]] || { echo 'MediaMTX binary missing from release archive' >&2; exit 1; }

if [[ -f "${DEST}/mediamtx.yml" ]]; then
  cp -p "${DEST}/mediamtx.yml" "${DEST}/mediamtx.yml.backup.$(date -u +%Y%m%dT%H%M%SZ)"
fi
install -m 0755 "${TEMP_DIR}/mediamtx" "${DEST}/mediamtx"
install -m 0644 "${SOURCE_DIR}/mediamtx.yml" "${DEST}/mediamtx.yml"
sudo install -m 0644 "${SOURCE_DIR}/daikin-camera.service" /etc/systemd/system/daikin-camera.service
sudo systemctl daemon-reload
sudo systemctl enable --now daikin-camera.service
printf '\n=== Status ===\n'
sudo systemctl --no-pager --full status daikin-camera.service || true
printf '\n=== Recent logs ===\n'
sudo journalctl -u daikin-camera.service --no-pager -n 25 || true
printf '\nPi 5 IP addresses:\n'
hostname -I || true
printf '\nHLS: http://<pi5-ip>:8888/daikin_cam/\nRTSP: rtsp://<pi5-ip>:8554/daikin_cam\n'
