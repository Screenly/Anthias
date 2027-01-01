"""
bin/install_host_agent.sh against stand-ins for the host.

The script swaps the host agent from the Python one in
~/installer_venv to the static binary, then removes the venv. Removing
it is only safe once the systemd unit can run the binary: a unit
installed before the binary existed runs the venv's Python and nothing
else, and is still active at that point, so a venv removed under it
leaves the device with no host agent on the next start.
"""

import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator

import pytest

REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), os.pardir),
)
SCRIPT = os.path.join(REPO_ROOT, 'bin', 'install_host_agent.sh')
TARGET = '/usr/local/bin/anthias-host-agent'

PYTHON_ONLY = '/home/pi/installer_venv/bin/python -m anthias_host_agent'

BINARY_WITH_FALLBACK = (
    f'/bin/sh -c if [ -x {TARGET} ]; then exec {TARGET}; fi; '
    'exec /home/pi/installer_venv/bin/python -m anthias_host_agent'
)


class Harness:
    def __init__(self, workdir: str) -> None:
        self.workdir = workdir
        self.bin_dir = os.path.join(workdir, 'bin')
        self.home = os.path.join(workdir, 'home')
        self.venv = os.path.join(self.home, 'installer_venv')
        self.exec_start_path = os.path.join(workdir, 'exec_start')
        self.log = os.path.join(workdir, 'calls.log')
        os.makedirs(self.bin_dir)
        os.makedirs(os.path.join(self.venv, 'bin'))
        log = self.log

        self._shim('sudo', '#!/bin/sh\nexec "$@"\n')
        self._shim('sleep', '#!/bin/sh\nexit 0\n')
        # The binary on the host differs from the one in the image, so
        # it gets installed. `install` and `mv` would write to
        # /usr/local/bin: record them instead.
        self._shim('cmp', '#!/bin/sh\nexit 1\n')
        self._shim('install', f'#!/bin/sh\necho "install $*" >> {log}\n')
        self._shim('mv', f'#!/bin/sh\necho "mv $*" >> {log}\n')
        self._shim(
            'getent',
            f'#!/bin/sh\necho "pi:x:1000:1000::{self.home}:/bin/bash"\n',
        )
        self._shim(
            'docker',
            '#!/bin/sh\n'
            'case "$1" in\n'
            '  create) echo fake-container ;;\n'
            '  cp)\n'
            '    printf \'#!/bin/sh\\necho "anthias-host-agent 0.1.0"\\n\''
            ' > "$3"\n'
            '    chmod +x "$3" ;;\n'
            'esac\n',
        )
        self._shim(
            'systemctl',
            '#!/bin/sh\n'
            f'echo "systemctl $*" >> {log}\n'
            'case "$1" in\n'
            '  show)\n'
            '    case "$3" in\n'
            f'      ExecStart) cat {self.exec_start_path} ;;\n'
            '      *) echo pi ;;\n'
            '    esac ;;\n'
            'esac\n',
        )

    def _shim(self, name: str, body: str) -> None:
        path = os.path.join(self.bin_dir, name)
        with open(path, 'w') as f:
            f.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    def run(self, exec_start: str) -> 'subprocess.CompletedProcess[str]':
        # What `systemctl show -p ExecStart --value` prints: the
        # effective command, after any drop-ins.
        with open(self.exec_start_path, 'w') as f:
            f.write(f'{{ path=/bin/sh ; argv[]={exec_start} ; }}\n')
        env = os.environ.copy()
        env['PATH'] = f'{self.bin_dir}:{env.get("PATH", "/usr/bin:/bin")}'
        return subprocess.run(
            [SCRIPT, 'ghcr.io/screenly/anthias-server:test-pi4-64'],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )

    @property
    def calls(self) -> list[str]:
        with open(self.log) as f:
            return f.read().splitlines()


@pytest.fixture
def harness() -> Iterator[Harness]:
    workdir = tempfile.mkdtemp(prefix='anthias-host-agent-test-')
    try:
        yield Harness(workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_venv_is_removed_once_the_unit_runs_the_binary(
    harness: Harness,
) -> None:
    result = harness.run(BINARY_WITH_FALLBACK)

    assert 'systemctl restart anthias-host-agent.service' in harness.calls
    assert not os.path.exists(harness.venv)
    assert 'Removed the retired host agent venv' in result.stdout


def test_venv_stays_while_the_unit_can_only_run_python(
    harness: Harness,
) -> None:
    result = harness.run(PYTHON_ONLY)

    # The binary is still installed, ready for the installer's new unit.
    assert any(call.startswith('mv ') for call in harness.calls)
    assert os.path.isdir(harness.venv)
    assert 'Removed the retired host agent venv' not in result.stdout
    assert 'Re-run the Anthias installer' in result.stderr
