#!/usr/bin/env python3
# Compare the two Raspberry Pi clocks when reviewing video and telemetry timing.
"""Read-only on Pi 4: bracket Pi 5 timestamps to estimate *current* Pi5-Pi4 clock offset."""
from pathlib import Path
import shlex
import statistics
import subprocess
import time

code = 'import sys,time\nfor _ in sys.stdin:\n print(time.time_ns(), flush=True)'
ssh = [
    'ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6',
    '-i', str(Path.home() / '.ssh/id_ed25519_daikin_pi5'),
    'daikin@172.20.10.6', 'python3 -u -c ' + shlex.quote(code)
]
proc = subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        text=True, bufsize=1)
samples = []
try:
    for _ in range(40):
        t0 = time.time_ns()
        proc.stdin.write('x\n')
        proc.stdin.flush()
        reply = proc.stdout.readline().strip()
        t1 = time.time_ns()
        if not reply:
            raise RuntimeError('No response from Pi 5; check ssh connectivity')
        remote_ns = int(reply)
        rtt_ms = (t1 - t0) / 1e6
        offset_ms = (remote_ns - (t0 + t1) / 2) / 1e6
        samples.append((rtt_ms, offset_ms, (remote_ns - t1) / 1e6, (remote_ns - t0) / 1e6))
        time.sleep(0.03)
finally:
    if proc.stdin:
        proc.stdin.close()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=5)

best = sorted(samples, key=lambda s: s[0])[:10]
median_offset = statistics.median(x[1] for x in best)
lower = max(x[2] for x in samples)
upper = min(x[3] for x in samples)
print('=== DAIKIN CURRENT PI CLOCK COMPARISON ===')
print('Sample count:', len(samples))
print('Minimum RTT: %.3f ms' % min(x[0] for x in samples))
print('Median of 10 lowest-RTT offsets (Pi5 minus Pi4): %+.3f ms' % median_offset)
print('Lowest-RTT offsets range: %+.3f to %+.3f ms' %
      (min(x[1] for x in best), max(x[1] for x in best)))
if lower <= upper:
    print('Clock-offset interval from message timing: [%+.3f, %+.3f] ms' % (lower, upper))
else:
    print('Clock-offset intervals do not overlap: possible clock slew/jitter during test')
print('Best single-probe midpoint bracket: +/- %.3f ms (RTT/2)' %
      (min(x[0] for x in samples) / 2))
print('NOTE: Network asymmetry adds unknown error; this is CURRENT clock difference,')
print('not the offset at the time of the recorded event and not camera latency.')
