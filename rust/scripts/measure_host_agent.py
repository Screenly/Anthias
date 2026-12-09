"""Measure the host agent's idle memory and CPU on the device it runs on.

Reads ``/proc`` for the running ``anthias-host-agent.service`` (or a
running PID given with ``--pid``): RSS and PSS once, then CPU time used
over an idle window. Run it before and after an upgrade to compare the
Python agent with the Rust one:

    sudo python3 rust/scripts/measure_host_agent.py --seconds 300

Standard library only, so it runs on a stock Raspberry Pi OS install.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import time
from pathlib import Path

UNIT = 'anthias-host-agent.service'
PROC = Path('/proc')


def service_pid() -> int:
    output = subprocess.run(
        ['systemctl', 'show', '--property=MainPID', '--value', UNIT],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    pid = int(output or 0)
    if pid == 0:
        raise SystemExit(f'{UNIT} is not running')
    return pid


def proc_dir(pid: int) -> Path:
    # Pick the entry out of the /proc listing rather than building the
    # path from the argument, so only a live process directory is used.
    wanted = str(pid)
    for entry in PROC.iterdir():
        if entry.name == wanted and entry.name.isdigit():
            return entry
    raise SystemExit(f'no running process with PID {pid}')


def status_kb(proc: Path, field: str) -> int:
    for line in (proc / 'status').read_text().splitlines():
        if line.startswith(f'{field}:'):
            return int(line.split()[1])
    raise SystemExit(f'no {field} for PID {proc.name}')


def pss_kb(proc: Path) -> int | None:
    try:
        rollup = (proc / 'smaps_rollup').read_text()
    except OSError:
        return None
    for line in rollup.splitlines():
        if line.startswith('Pss:'):
            return int(line.split()[1])
    return None


def cpu_ticks(proc: Path) -> int:
    # Fields after the parenthesised command name; utime and stime are
    # the 14th and 15th fields overall.
    stat = (proc / 'stat').read_text()
    fields = stat[stat.rindex(')') + 2 :].split()
    return int(fields[11]) + int(fields[12])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--pid', type=int, help='measure this PID instead')
    parser.add_argument('--seconds', type=float, default=300)
    options = parser.parse_args()

    proc = proc_dir(options.pid or service_pid())
    executable = os.readlink(proc / 'exe')
    hz = os.sysconf('SC_CLK_TCK')

    start_ticks = cpu_ticks(proc)
    start = time.monotonic()
    time.sleep(options.seconds)
    ticks = cpu_ticks(proc) - start_ticks
    elapsed = time.monotonic() - start

    pss = pss_kb(proc)
    print(f'pid {proc.name}: {executable}')
    print(f'VmRSS  {status_kb(proc, "VmRSS")} kB')
    print(f'VmHWM  {status_kb(proc, "VmHWM")} kB (peak RSS)')
    print(f'Pss    {pss if pss is not None else "n/a"} kB')
    print(
        f'CPU    {ticks / hz:.2f} s over {elapsed:.0f} s idle '
        f'({100 * ticks / hz / elapsed:.3f}%)'
    )


if __name__ == '__main__':
    main()
