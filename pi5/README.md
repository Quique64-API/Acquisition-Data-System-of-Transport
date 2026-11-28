# DAIKIN - Pi 5 camera recovery kit (reconstructed, 2026-11-22)

## Source and limitations

Reconstructed from project history of a previously running **Raspberry Pi 5** called `daikin-2` (user `daikin`). These are *not* original files recovered from the failed microSD card. The original MediaMTX binary is not embedded in this archive and is downloaded from its official GitHub release at installation time. Original video recordings cannot be reconstructed.

Known-deployed configuration (November 2026): MediaMTX **v1.21.3**, Pi CSI camera (Camera Module 3 Wide in project equipment), `daikin_cam`, 1280 x 720 @ 20 FPS, software H.264 at 4 Mbit/s, HLS `:8888`, WebRTC `:8889`, RTSP `:8554`, 5-minute fragmented-MP4 segments, 1-second parts, recording path `~/daikin-camera/recordings/daikin_cam`, no automatic deletion.

## Before deploying

1. Raspberry Pi OS **64-bit**, user **`daikin`**, hostname **`daikin-2`**, SSH enabled, Pi Camera connected to a CSI port. Confirm the device's CURRENT IP via `hostname -I`; former `172.20.10.6` was DHCP, not guaranteed.
2. Connect Pi 5 to network/internet with a stable PSU. Avoid uncontrolled power interruptions.
3. First verify camera detection (before starting MediaMTX):
   ```sh
   rpicam-hello --list-cameras
   ```
   If command is missing, check/install appropriate `rpicam-apps` or `rpicam-apps-lite` package from the Raspberry Pi OS repository; Raspberry Pi OS typically includes these.

## Copy from Windows to Pi 5

From PowerShell in the extracted folder:
```powershell
scp -r .\DAIKIN_PI5_Restore_2026-11-22 daikin@<CURRENT_PI5_IP>:/home/daikin/
```

## Install (SSH on Pi 5)

```bash
cd /home/daikin/DAIKIN_PI5_Restore_2026-11-22
bash install_pi5.sh
```

Note: installer does NOT wipe OS or delete existing video, but does replace MediaMTX config and systemd service, backing up any existing `mediamtx.yml`.

## Validate

```bash
bash check_pi5.sh
sudo journalctl -u daikin-camera.service --no-pager -n 60
curl -I http://127.0.0.1:8888/daikin_cam/
```

Live stream from laptop or Pi 4, replacing IP with current Pi 5 address:
- `http://<CURRENT_PI5_IP>:8888/daikin_cam/`
- `rtsp://<CURRENT_PI5_IP>:8554/daikin_cam`
- `http://<CURRENT_PI5_IP>:8889/daikin_cam/`

Wait at least five minutes for completed 5-minute MP4 segments, then inspect:
```bash
find ~/daikin-camera/recordings -type f -name '*.mp4' -ls | tail
```

A 4 Mb/s stream uses roughly 1.8 GB/hour before overhead. `recordDeleteAfter: 0s` never cleans old recordings: monitor disk space to avoid a full microSD card.

## SSH from Pi 4

The previous Pi 4 had a **private** key at `~/.ssh/id_ed25519_daikin_pi5`. Do NOT copy that private key to Pi 5. Generate its public half on Pi 4 if necessary:
```bash
ssh-keygen -y -f ~/.ssh/id_ed25519_daikin_pi5 > ~/.ssh/id_ed25519_daikin_pi5.pub
ssh-copy-id -i ~/.ssh/id_ed25519_daikin_pi5.pub daikin@<CURRENT_PI5_IP>
ssh -i ~/.ssh/id_ed25519_daikin_pi5 daikin@<CURRENT_PI5_IP> hostname
```
If SSH warns about a changed host key after OS reinstall, first verify Pi 5's current IP/host identity, then update the stale known_hosts entry with `ssh-keygen -R <CURRENT_PI5_IP>` and connect again.

## Ownership and boundaries

Pi 4 (`daikin-pi4`, previously `172.20.10.2`) owns ESP32 TCP acquisition on ports 3333/3334/3335, dashboard on 8055, and sensor CSV logging. Do NOT install or overwrite Pi 4 dashboard or recorder files on Pi 5. The older Pi 5 installation was a standalone camera server/recorder; synchronized session controls were work in progress. The optional `session_times.log` (historical timestamps) and old recordings cannot be reconstructed.

## Power safety

Always shut down using `sudo shutdown -h now`, then remove power after shutdown. Use stable, appropriate Pi 5 power. Pi 5 recording to microSD is sensitive to abrupt shutdowns; consider a battery UPS if this is for road tests.

References: https://mediamtx.org/docs/references/configuration-file and https://www.raspberrypi.com/documentation/accessories/camera-software.html
