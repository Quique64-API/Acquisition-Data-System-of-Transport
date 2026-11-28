#!/usr/bin/env python3
# Receive sensor frames on the Pi 4 and monitor acquisition continuity.
"""Raspberry Pi TCP receiver for MPU6500, BME280, and legacy DHT11 frames.

Run BEFORE starting ESP32 A, or wait for its automatic TCP reconnect.
Standard library only (Python 3.9+). Preserves recording formats and enforces
an accelerometer inactivity watchdog; systemd Restart=always recovers sessions.
"""
import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import time

from protocol import ID_ACCEL, ID_DHT, ID_ENV, ID_STATUS, FrameParser, SENSORS, unpack_values


def d_u32(a, b):
    return (a - b) & 0xffffffff


def iso_time():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def serve(bind: str, port: int, duration: float, wait_seconds: float,
          outdir: Path, allow_ip: str = None, quiet: bool = False,
          accel_timeout_seconds: float = 8.0):
    if duration <= 0:
        raise ValueError('duration must be positive')
    if accel_timeout_seconds <= 0:
        raise ValueError('accel_timeout_seconds must be positive')
    name = 'real_tcp_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    run = outdir / name
    run.mkdir(parents=True, exist_ok=True)
    parser = FrameParser()
    metrics = {'acceleration': 0, 'dht11': 0, 'bme280': 0, 'status': 0,
               'dht_valid': 0, 'dht_invalid': 0, 'bme_valid': 0, 'bme_invalid': 0, 'clipped_accel': 0}
    seq_gaps = {'acceleration': 0, 'dht11': 0, 'bme280': 0, 'status': 0}
    global_gaps = 0
    out_of_order = 0
    prev_stream = {}
    prev_global = None
    prev_boot = None
    prev_accel_us = None
    accel_periods = []
    started = None
    started_utc = None
    finished = None
    client_ip = None
    disconnected = False
    watchdog_triggered = False
    frames_total = 0
    raw_bytes = 0
    t_listen = time.monotonic()

    with (run / 'acceleration.csv').open('w', newline='', encoding='utf-8') as accelfile, \
         (run / 'acceleration_frequency.csv').open('w', newline='', encoding='utf-8') as fftfile, \
         (run / 'dht11.csv').open('w', newline='', encoding='utf-8') as dhtfile, \
         (run / 'bme280.csv').open('w', newline='', encoding='utf-8') as bmefile, \
         (run / 'status.csv').open('w', newline='', encoding='utf-8') as statusfile, \
         (run / 'packets.jsonl').open('w', encoding='utf-8') as jl, \
         (run / 'wire.bin').open('wb') as wire:
        accel_writer = csv.writer(accelfile)
        accel_writer.writerow(['recv_utc', 'boot_id', 'frame_seq', 'stream_seq', 'esp_us',
                               'ax_g', 'ay_g', 'az_g', 'clip_flags'])
        fft_writer = csv.writer(fftfile)
        fft_writer.writerow(['seq','t_us','ax_g','ay_g','az_g'])
        dht_writer = csv.writer(dhtfile)
        dht_writer.writerow(['recv_utc', 'boot_id', 'frame_seq', 'stream_seq', 'esp_us',
                             'valid', 'temperature_c', 'humidity_pct'])
        bme_writer = csv.writer(bmefile)
        bme_writer.writerow([
            'recv_utc', 'boot_id', 'frame_seq', 'stream_seq',
            'esp_us', 'temp_c', 'humidity_pct',
            'pressure_pa', 'pressure_hpa', 'valid'
        ])
        status_writer = csv.writer(statusfile)
        status_writer.writerow(['recv_utc', 'boot_id', 'frame_seq', 'stream_seq', 'esp_us',
                                'accel_missed_low16', 'imu_i2c_errors_low16',
                                'queue_drops_low16', 'dht_errors_low16'])
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((bind, port))
            server.listen(1)
            server.settimeout(1.0)
            print(f'DAIKIN REAL SENSOR TCP | listening on {bind}:{port}', flush=True)
            print('Start this before powering/uploading the ESP32.', flush=True)
            while started is None and time.monotonic() - t_listen < wait_seconds:
                try:
                    conn, address = server.accept()
                except socket.timeout:
                    continue
                client_ip = address[0]
                if allow_ip and client_ip != allow_ip:
                    print(f'Rejected unexpected client {client_ip}', flush=True)
                    conn.close()
                    continue
                print(f'TCP client connected: {address}', flush=True)
                with conn:
                    conn.settimeout(0.5)
                    # Protect the 100 Hz stream, even if STATUS/BME packets continue.
                    # Start grace period on connection; reset only on valid MPU frames.
                    last_accel_rx = time.monotonic()
                    while True:
                        now = time.monotonic()
                        if started is not None and now - started >= duration:
                            break
                        if now - last_accel_rx >= accel_timeout_seconds:
                            disconnected = True
                            watchdog_triggered = True
                            print(
                                f'WATCHDOG: no valid MPU6500 frame for '
                                f'{accel_timeout_seconds:g}s; closing TCP connection.',
                                flush=True,
                            )
                            break
                        try:
                            chunk = conn.recv(4096)
                        except socket.timeout:
                            continue
                        except OSError as exc:
                            disconnected = True
                            print(f'TCP receive error: {exc}', flush=True)
                            break
                        if not chunk:
                            disconnected = True
                            print('Client disconnected.', flush=True)
                            break
                        wire.write(chunk)
                        raw_bytes += len(chunk)
                        for pkt in parser.feed(chunk):
                            if started is None:
                                started = time.monotonic()
                                started_utc = iso_time()
                                print('First valid sample received; recording timer started.', flush=True)
                            frames_total += 1
                            if prev_boot is not None and pkt.boot_id != prev_boot:
                                print('WARNING: ESP32 boot ID changed, resetting sequence reference.', flush=True)
                                prev_global = None
                                prev_stream.clear()
                                prev_accel_us = None
                            prev_boot = pkt.boot_id
                            if prev_global is not None:
                                diff = d_u32(pkt.frame_seq, prev_global)
                                if 1 < diff < 0x80000000:
                                    global_gaps += diff - 1
                                elif diff != 1:
                                    out_of_order += 1
                            prev_global = pkt.frame_seq
                            category = SENSORS[pkt.can_id]
                            if category in prev_stream:
                                diff = d_u32(pkt.stream_seq, prev_stream[category])
                                if 1 < diff < 0x80000000:
                                    seq_gaps[category] += diff - 1
                            prev_stream[category] = pkt.stream_seq
                            values = unpack_values(pkt)
                            recv_utc = iso_time()
                            common = [recv_utc, pkt.boot_id, pkt.frame_seq,
                                      pkt.stream_seq, pkt.sample_us]
                            metrics[category] += 1
                            if pkt.can_id == ID_ACCEL:
                                last_accel_rx = time.monotonic()
                                accel_writer.writerow(common + [values['ax_g'], values['ay_g'],
                                                              values['az_g'], values['clip_flags']])
                                fft_writer.writerow([pkt.stream_seq, pkt.sample_us,
                                                     values['ax_g'], values['ay_g'], values['az_g']])
                                if values['clip_flags']:
                                    metrics['clipped_accel'] += 1
                                if prev_accel_us is not None:
                                    interval = d_u32(pkt.sample_us, prev_accel_us)
                                    if interval < 1_000_000:
                                        accel_periods.append(interval)
                                prev_accel_us = pkt.sample_us
                            elif pkt.can_id == ID_DHT:
                                dht_writer.writerow(common + [int(values['valid']),
                                                            values['temperature_c'], values['humidity_pct']])
                                metrics['dht_valid' if values['valid'] else 'dht_invalid'] += 1
                            elif pkt.can_id == ID_ENV:
                                bme_writer.writerow(common + [
                                    values['temp_c'], values['humidity_pct'],
                                    values['pressure_pa'], values['pressure_hpa'],
                                    int(values['valid'])
                                ])
                                bmefile.flush()
                                metrics[
                                    'bme_valid' if values['valid'] else 'bme_invalid'
                                ] += 1
                            elif pkt.can_id == ID_STATUS:
                                status_writer.writerow(common + list(values.values()))
                            jl.write(json.dumps({'kind': category, 'recv_utc': recv_utc,
                                                 'boot_id': pkt.boot_id,
                                                 'frame_seq': pkt.frame_seq,
                                                 'stream_seq': pkt.stream_seq,
                                                 'esp_us': pkt.sample_us,
                                                 **values}, separators=(',', ':')) + '\n')
                        if started is not None and time.monotonic() - started >= duration:
                            break
                if started is not None:
                    break
        finished = time.monotonic()

    import statistics
    med_interval = statistics.median(accel_periods) if accel_periods else None
    result = {
        'status': 'NO_DATA' if started is None else ('CHECK' if parser.invalid or
                   seq_gaps['acceleration'] or metrics['clipped_accel'] or
                   metrics['dht_invalid'] or metrics['bme_invalid'] or disconnected else 'RECORDED'),
        'first_sample_utc': started_utc,
        'requested_duration_s': duration,
        'active_duration_s': round(finished - started, 3) if started else 0,
        'tcp_client_ip': client_ip,
        'client_disconnected_early': disconnected,
        'accelerometer_watchdog_triggered': watchdog_triggered,
        'accelerometer_watchdog_timeout_s': accel_timeout_seconds,
        'frame_count': frames_total,
        'bytes_received': raw_bytes,
        'sensor_counts': metrics,
        'sequence_gaps_by_stream': seq_gaps,
        'global_frame_gaps': global_gaps,
        'global_out_of_order_or_duplicate': out_of_order,
        'crc_and_framing_failures': parser.invalid,
        'frame_errors_by_type': parser.errors,
        'median_accelerometer_interval_us': med_interval,
        'median_accelerometer_rate_hz': round(1e6 / med_interval, 3) if med_interval else None,
        'note': 'Calibration already applied in ESP32 firmware; acceleration CSV in g. '
                'Sample timestamps from ESP32 micros() wrap every ~71.6 min. '
                'No hourly reliability or physical CAN acceptance is implied.'
    }
    (run / 'summary.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print('\nDAIKIN MPU-6500 + DHT11 TCP SUMMARY')
    print(f"Accel samples={metrics['acceleration']}, DHT readings={metrics['dht11']} "
          f"(valid={metrics['dht_valid']}), status packets={metrics['status']}")
    print(f"Accel median rate={result['median_accelerometer_rate_hz']} Hz, "
          f"accel sequence gaps={seq_gaps['acceleration']}")
    print(f"CRC/framing failures={parser.invalid}, global missing frames={global_gaps}")
    print('Saved:', run)
    return result, run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=3333)
    parser.add_argument('--bind', default='0.0.0.0')
    parser.add_argument('--duration', type=float, default=30)
    parser.add_argument('--wait-seconds', type=float, default=120)
    parser.add_argument('--accel-timeout-seconds', type=float, default=8.0,
                        help='Close a connection after this many seconds without MPU6500 packets')
    parser.add_argument('--allow-ip', help='Optional ESP32 source IP allowlist')
    parser.add_argument('--outdir', type=Path, default=Path('logs/real_sensor_tcp_runs'))
    args = parser.parse_args()
    serve(args.bind, args.port, args.duration, args.wait_seconds, args.outdir,
          args.allow_ip, accel_timeout_seconds=args.accel_timeout_seconds)

if __name__ == '__main__':
    main()
