"""
eglfs_has_display in bin/lib/viewer/platform_eglfs.sh, against a fake DRM
sysfs tree.

It gates the first launch on eglfs boards (Pi 4, Pi 3 64-bit). The viewer
exits for a container restart when Qt finds no screen and the kernel has
no connector with a mode (``_eglfs_display_absent``), so this guard has to
use the same rule: a present connector *with modes*. If it passed a
modeless connector, that restart would not wait and would loop (Sentry
ANTHIAS-6W: both HDMI ports dark, Qt logs 'No modes available' and
aborts).
"""

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LIB = REPO_ROOT / 'bin' / 'lib' / 'viewer' / 'platform_eglfs.sh'


def _connector(root: Path, name: str, status: str, modes: str = '') -> Path:
    connector = root / name
    connector.mkdir(parents=True)
    (connector / 'status').write_text(status + '\n')
    (connector / 'modes').write_text(modes)
    return connector


def _has_display(root: Path) -> bool:
    env = dict(os.environ, ANTHIAS_DRM_SYSFS=str(root))
    result = subprocess.run(
        ['bash', '-c', f'source "{LIB}"; eglfs_has_display'],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode in (0, 1), result.stderr
    return result.returncode == 0


def test_connected_display_with_modes(tmp_path: Path) -> None:
    _connector(tmp_path, 'card1-HDMI-A-1', 'connected', '1920x1080\n')
    _connector(tmp_path, 'card1-HDMI-A-2', 'disconnected')
    assert _has_display(tmp_path) is True


def test_everything_disconnected(tmp_path: Path) -> None:
    _connector(tmp_path, 'card1-HDMI-A-1', 'disconnected')
    _connector(tmp_path, 'card1-HDMI-A-2', 'disconnected')
    _connector(tmp_path, 'card1-Writeback-1', 'unknown')
    assert _has_display(tmp_path) is False


def test_unknown_connector_without_modes_is_not_a_display(
    tmp_path: Path,
) -> None:
    """eglfs_kms cannot drive a connector with no mode. Counting one as a
    display is what let the viewer start into a Qt abort."""
    _connector(tmp_path, 'card1-HDMI-A-1', 'disconnected')
    _connector(tmp_path, 'card1-Composite-1', 'unknown')
    assert _has_display(tmp_path) is False


def test_unknown_connector_with_modes_still_counts(tmp_path: Path) -> None:
    """Some bridges report 'unknown' for a real display."""
    _connector(tmp_path, 'card1-DPI-1', 'unknown', '800x480\n')
    assert _has_display(tmp_path) is True


@pytest.mark.parametrize('status', ['connected', 'unknown'])
def test_writeback_never_counts(tmp_path: Path, status: str) -> None:
    _connector(tmp_path, 'card1-Writeback-1', status, '1920x1080\n')
    assert _has_display(tmp_path) is False


def test_connected_without_modes_is_reprobed(tmp_path: Path) -> None:
    """A connected display whose EDID has not been read yet gets a forced
    re-probe. The fake status node just records the write; the real one
    makes the kernel re-read EDID."""
    connector = _connector(tmp_path, 'card1-HDMI-A-1', 'connected')
    assert _has_display(tmp_path) is False
    assert (connector / 'status').read_text() == 'detect\n'


def test_healthy_connector_is_not_reprobed(tmp_path: Path) -> None:
    connector = _connector(
        tmp_path, 'card1-HDMI-A-1', 'connected', '1920x1080\n'
    )
    assert _has_display(tmp_path) is True
    assert (connector / 'status').read_text() == 'connected\n'
