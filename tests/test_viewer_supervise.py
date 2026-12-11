"""
viewer_supervise_until_exit in bin/lib/viewer/common.sh.

On cage boards (x86, arm64, Pi 5) cage is the viewer's parent. If cage dies
the viewer keeps running without a compositor and only exits after its
webview retry budget, as a crash report (Sentry ANTHIAS-S, ANTHIAS-M). The
supervisor has to return as soon as either process is gone.

The stand-in processes are started by the same bash that supervises them,
as start_viewer.sh starts cage, so bash reaps them when they exit.
"""

import os
import subprocess
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LIB = REPO_ROOT / 'bin' / 'lib' / 'viewer' / 'common.sh'


def _supervise(script: str) -> tuple[float, str]:
    env = dict(os.environ, VIEWER_SUPERVISE_INTERVAL_S='0.05')
    started = time.monotonic()
    result = subprocess.run(
        [
            'bash',
            '-c',
            f'source "{LIB}"\n{script}\nkill $v $c 2>/dev/null || true',
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=True,
    )
    return time.monotonic() - started, result.stdout


def test_returns_when_the_viewer_exits() -> None:
    elapsed, output = _supervise(
        'sleep 0.3 & v=$!; sleep 30 & c=$!\n'
        'viewer_supervise_until_exit "$v" "$c"'
    )
    assert elapsed < 10
    assert 'cage' not in output


def test_returns_when_cage_exits_while_the_viewer_runs() -> None:
    elapsed, output = _supervise(
        'sleep 30 & v=$!; sleep 0.3 & c=$!\n'
        'viewer_supervise_until_exit "$v" "$c"\n'
        'echo "cage was $c"'
    )
    assert elapsed < 10
    cage_pid = output.rsplit('cage was ', 1)[1].strip()
    assert f'cage (pid {cage_pid}) exited' in output


def test_without_cage_only_the_viewer_counts() -> None:
    elapsed, output = _supervise(
        'sleep 0.3 & v=$!; c=\nviewer_supervise_until_exit "$v" ""'
    )
    assert elapsed < 10
    assert output == ''
