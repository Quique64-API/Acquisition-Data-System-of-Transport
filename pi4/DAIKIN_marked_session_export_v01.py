#!/usr/bin/env python3
# Process a recorded acquisition session for offline analysis.
"""DAIKIN marked-session ZIP exporter v0.1 (Pi 4, non-destructive).

Reads pre-existing timestamp-marked sessions plus continuously recorded sensor logs.
Reuses the v0.4.4.1 decoder and optional Pi5 video helpers WITHOUT changing them.

Usage on Pi4:
  ~/daikin-v04_2/.venv/bin/python ~/DAIKIN_marked_session_export_v01.py --session latest
  ~/daikin-v04_2/.venv/bin/python ~/DAIKIN_marked_session_export_v01.py --session latest --include-video

A marked session is NOT a time-synchronization calibration. Acceleration, GPS and
Pitot are filtered by Pi4 reception UTC. BME280 samples are assigned approximate
UTC by correlating ESP32 boot/frame/sample timestamps with nearby acceleration
records, choosing the lowest observed lag among local references. Boundary
inclusion and Pi5 file-name-based camera timestamps are APPROXIMATE.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
import csv
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import zipfile

HOME = Path.home()
PROJECT = HOME / "daikin-data-logger/DAIKIN_MPU_DHT_WiFi_TCP_v01"
RUNS = PROJECT / "logs/real_sensor_tcp_runs"
MARKERS = PROJECT / "logs/marked_sessions"
OUTPUT = HOME / "daikin-v04_4_1/marked_exports"
GPS = HOME / "daikin-v04_2/logs/node_a/gps.csv"
PITOT = HOME / "daikin-v04_2/logs/node_b/pitot.csv"
LIBRARY = HOME / "daikin-v04_4_1/pi4"
sys.path.insert(0, str(LIBRARY))
SESSION_RE = re.compile(r"^\d{8}T\d{6}_\d{6}Z$")
RUN_RE = re.compile(r"^real_tcp_\d{8}T\d{6}Z$")


def iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Timezone-naive timestamp: " + value)
    return dt.astimezone(timezone.utc)


def load_marker(which: str):
    if which == "latest":
        path = MARKERS / "latest.json"
    else:
        if not SESSION_RE.fullmatch(which):
            raise ValueError("Invalid session ID")
        path = MARKERS / (which + ".json")
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("schema") != "DAIKIN_marked_session_v1":
        raise ValueError("Unexpected marker schema")
    sid = record.get("session_id", "")
    if not SESSION_RE.fullmatch(sid):
        raise ValueError("Invalid marker session ID")
    if record.get("status") != "finished" or not record.get("end_utc"):
        raise ValueError("Session must be finished before exporting")
    start = iso_utc(record["start_utc"])
    end = iso_utc(record["end_utc"])
    if end <= start:
        raise ValueError("Invalid marked-session window")
    return record, start, end


def candidate_runs(start, end):
    """The installed logger was verified at 7200s; allow 4h of lookback."""
    if not RUNS.is_dir():
        raise FileNotFoundError(RUNS)
    found = []
    for p in sorted(RUNS.iterdir()):
        if not p.is_dir() or not RUN_RE.fullmatch(p.name):
            continue
        nominal = datetime.strptime(p.name[9:], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if start - timedelta(hours=4) <= nominal <= end + timedelta(minutes=10):
            if (p / "acceleration.csv").is_file():
                found.append(p)
    return found


def filter_csv(source, destination, time_column, start, end, *, add_source=False, source_name=""):
    count = 0
    with source.open("r", newline="", encoding="utf-8") as src:
        reader = csv.DictReader(src)
        names = reader.fieldnames or []
        if time_column not in names:
            raise ValueError(f"{source} lacks {time_column}")
        fields = names + (["source_run"] if add_source and "source_run" not in names else [])
        write_header = not destination.exists()
        with destination.open("a", newline="", encoding="utf-8") as target:
            writer = csv.DictWriter(target, fieldnames=fields, extrasaction="ignore")
            if write_header:
                writer.writeheader()
            for row in reader:
                try:
                    moment = iso_utc(row[time_column])
                except (KeyError, ValueError, TypeError):
                    continue
                if start <= moment <= end:
                    if add_source:
                        row["source_run"] = source_name
                    writer.writerow(row)
                    count += 1
    return count


def acceleration_and_anchors(runs, temp, start, end):
    """Keep ~5Hz local accelerometer references per ESP32 boot for BME alignment."""
    out = temp / "acceleration.csv"
    anchors = {}
    counts = {}
    # Extend 5 seconds beyond the marker to support estimated BME UTC near edges.
    extended_start, extended_end = start - timedelta(seconds=5), end + timedelta(seconds=5)
    for path in runs:
        count, retained = 0, 0
        source = path / "acceleration.csv"
        with source.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            names = reader.fieldnames or []
            required = {"recv_utc", "esp_us", "boot_id", "frame_seq"}
            if not required.issubset(names):
                raise ValueError(f"Missing accelerometer timestamp columns: {source}")
            write_header = not out.exists()
            with out.open("a", newline="", encoding="utf-8") as target:
                writer = csv.DictWriter(target, fieldnames=names + ["source_run"], extrasaction="ignore")
                if write_header:
                    writer.writeheader()
                for row in reader:
                    try:
                        recv = iso_utc(row["recv_utc"])
                        boot = row["boot_id"]
                        seq = int(row["frame_seq"])
                        sample_us = int(row["esp_us"])
                    except (ValueError, KeyError, TypeError):
                        continue
                    if extended_start <= recv <= extended_end:
                        retained += 1
                        if retained % 20 == 1:  # ~5 anchors/s, bounded over long recordings
                            anchors.setdefault(path.name, {}).setdefault(boot, []).append(
                                (seq, recv, sample_us))
                    if start <= recv <= end:
                        row["source_run"] = path.name
                        writer.writerow(row)
                        count += 1
        if count:
            counts[path.name] = count
    for bootmap in anchors.values():
        for boot in bootmap:
            bootmap[boot].sort(key=lambda item: item[0])
    return out, anchors, counts


def signed_u32_diff(a, b):
    return ((a - b + (1 << 31)) % (1 << 32)) - (1 << 31)


def estimate_env_utc(env, refs):
    """Approximate UTC with local accelerometer references of same boot ID.

    The minimum of adjacent reception-anchored estimates mitigates TCP bursting,
    but DOES NOT remove unmeasured minimum pipeline latency.
    """
    seqs = [a[0] for a in refs]
    ix = bisect_left(seqs, int(env["frame_seq"]))
    estimates = []
    for seq, received, us in refs[max(0, ix - 12):ix + 12]:
        dt_us = signed_u32_diff(int(env["sample_us"]), us)
        if abs(dt_us) > 5_000_000:
            continue
        estimates.append(received + timedelta(microseconds=dt_us))
    return min(estimates) if estimates else None


def export_bme(runs, anchors, temp, start, end):
    from decode_esp32_a_wire import decode_file
    dest = temp / "bme280.csv"
    fields = ["sample_utc_estimated", "source_run", "sample_us", "boot_id",
              "stream_seq", "frame_seq", "temp_c", "humidity_pct", "pressure_pa",
              "pressure_hpa", "valid", "timing_method"]
    total = 0
    invalid_anchor = 0
    boundary = 0
    with dest.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for run in runs:
            wire = run / "wire.bin"
            if not wire.is_file():
                continue
            run_temp = temp / ("decoded_" + run.name)
            decode_file(wire, run_temp, include_accel=False)
            derived = run_temp / "bme280.csv"
            with derived.open(newline="", encoding="utf-8") as src:
                for env in csv.DictReader(src):
                    ref = anchors.get(run.name, {}).get(str(env["boot_id"]), [])
                    estimated = estimate_env_utc(env, ref) if ref else None
                    if estimated is None:
                        invalid_anchor += 1
                        continue
                    # +/- 300ms accounts for unknown minimum WiFi reception lag.
                    if not (start - timedelta(milliseconds=300) <= estimated <=
                            end + timedelta(milliseconds=300)):
                        continue
                    if not (start <= estimated <= end):
                        boundary += 1
                    env.update({"source_run": run.name,
                                "sample_utc_estimated": estimated.isoformat(timespec="milliseconds"),
                                "timing_method": "ESP32 frame/boot/micros relative to Pi4 accel recv UTC"})
                    writer.writerow(env)
                    total += 1
    return dest, {"samples": total,
                  "samples_near_boundary_300ms": boundary,
                  "unmatched_unanchored_decoded_samples": invalid_anchor}


def archive(record, start, end, *, include_video):
    from session_export_v0441 import (Settings, list_pi5_clips,
         select_overlapping_clips, fetch_pi5_video, sha256_file)

    sid = record["session_id"]
    suffix = "complete" if include_video else "sensors"
    OUTPUT.mkdir(parents=True, exist_ok=True)
    target = OUTPUT / f"DAIKIN_marked_{sid}_{suffix}.zip"
    if target.exists():
        raise FileExistsError(f"Archive already exists (never overwrite): {target}")
    runs = candidate_runs(start, end)
    if not runs:
        raise RuntimeError("No candidate Pi4 logger runs. Check session window and run filenames.")
    settings = Settings.defaults()
    with tempfile.TemporaryDirectory(prefix="daikin_marked_", dir=OUTPUT) as td:
        temp = Path(td)
        acceleration, anchors, per_run = acceleration_and_anchors(runs, temp, start, end)
        gps = temp / "gps.csv"
        pitot = temp / "pitot.csv"
        counts = {
            "acceleration": sum(per_run.values()),
            "gps": filter_csv(GPS, gps, "received_utc", start, end),
            "pitot": filter_csv(PITOT, pitot, "received_utc", start, end),
        }
        bme, bme_details = export_bme(runs, anchors, temp, start, end)
        counts["bme280"] = bme_details["samples"]
        if any(counts[x] <= 0 for x in ("acceleration", "gps", "pitot", "bme280")):
            raise RuntimeError(f"One or more channels empty; refusing complete sensor archive: {counts}")

        videos = []
        video_status = "not_requested"
        video_coverage = None
        camera_clock_note = "Pi5 filename local-time start is an estimate, not exposure time"
        if include_video:
            clips, pi5_offset = list_pi5_clips(settings, start, end)
            clips, video_coverage = select_overlapping_clips(clips, start, end, min_coverage=0.90)
            for clip in clips:
                path = temp / clip.filename
                fetch_pi5_video(settings, clip, path)
                videos.append({"path": path, "name": clip.filename,
                               "source_path": clip.source_path,
                               "estimated_start_utc": clip.start_utc.isoformat(),
                               "duration_s": clip.duration_s,
                               "size_bytes": path.stat().st_size,
                               "sha256": sha256_file(path)})
            video_status = "segments_copied_size_verified"
            camera_clock_note += f"; Pi5 local UTC offset at export: {pi5_offset}"

        manifest = {
            "schema": "DAIKIN_marked_export_v0.1",
            "session_id": sid,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "window_start_utc": start.isoformat(),
            "window_end_utc": end.isoformat(),
            "duration_seconds": (end-start).total_seconds(),
            "sensor_counts": counts,
            "sensor_rates_per_second": {k: round(v/(end-start).total_seconds(), 4) for k,v in counts.items()},
            "logger_runs_examined": [p.name for p in runs],
            "logger_runs_with_acceleration_in_window": per_run,
            "bme_timing": {**bme_details,
                "note": "Estimated UTC from boot/frame/micros and lowest local Pi4 receive lag."
                        " +/-300ms boundary allowance; not a camera/sensor synchronization calibration."},
            "video": {"status": video_status, "coverage_fraction_estimated": video_coverage,
                      "source_clips": [{k:v for k,v in entry.items() if k!="path"} for entry in videos],
                      "timing_note": camera_clock_note},
            "integrity_note": "Original CSV, wire.bin, camera files and running services are not changed."
                              " CSV inclusion is by Pi4 reception UTC except approximate BME sample UTC."
                              " These counts do not prove loss-free acquisition.",
            "limitations": ["No frame-accurate video timing", "No independently calibrated ESP32 absolute UTC",
                            "Live logger inputs may be appended during export; derived output is a snapshot"],
        }
        archive_file = temp / "partial.zip"
        with zipfile.ZipFile(archive_file, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=5, allowZip64=True) as z:
            z.writestr(f"{sid}/metadata/session.json", json.dumps(record, indent=2) + "\n")
            z.writestr(f"{sid}/metadata/manifest.json", json.dumps(manifest, indent=2) + "\n")
            for name, path in [("acceleration", acceleration), ("bme280", bme),
                               ("gps", gps), ("pitot", pitot)]:
                z.write(path, f"{sid}/sensors/{name}.csv")
            for v in videos:
                z.write(v["path"], f"{sid}/video/{v['name']}")
        with zipfile.ZipFile(archive_file, "r") as z:
            corrupted = z.testzip()
            if corrupted:
                raise RuntimeError(f"ZIP CRC verification failed at {corrupted}")
        os.replace(archive_file, target)
    print("ARCHIVE:", target)
    print("SENSOR COUNTS:", json.dumps(counts, sort_keys=True))
    print("BME TIMING:", json.dumps(bme_details, sort_keys=True))
    print("VIDEO:", video_status, "coverage:", video_coverage)
    print("CRC: PASS (archive entries)")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", default="latest",
                        help="Marked session ID or 'latest' (default)")
    parser.add_argument("--include-video", action="store_true",
                        help="Copy full overlapping MP4 segments; requires >=90%% estimated coverage")
    args = parser.parse_args()
    record, start, end = load_marker(args.session)
    archive(record, start, end, include_video=args.include_video)


if __name__ == "__main__":
    main()
