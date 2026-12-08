"""Tests for the backup / migrate / restore step in ``bin/start_server.sh``.

``dbrestore`` with no file name restores the newest backup on disk. It
used to run whenever ``dbbackup`` *or* ``migrate`` failed, so a failed
backup put the previous start's backup over the live database: changes
since then were lost and, across an upgrade, the schema went back to
one the code no longer matches (Sentry ANTHIAS-6V, ANTHIAS-6Z,
ANTHIAS-7W, and the "no such table" of ANTHIAS-7E).

The step is run here under a real bash with ``python`` replaced by a
stub that records each management command and fails the ones it is
told to, so the shell's control flow itself is what gets tested.
"""

import os
import subprocess
from pathlib import Path

import pytest

START_SERVER_SH = Path(__file__).resolve().parents[1] / 'bin/start_server.sh'
LIVE_DB = '/data/.anthias/anthias.db'


def _migration_step() -> str:
    text = START_SERVER_SH.read_text()
    start = text.index('echo "Running migration..."')
    end = text.index('UVICORN_BIND_HOST=')
    return text[start:end]


def _run(
    tmp_path: Path, failing: set[str], db_exists: bool = True
) -> list[str]:
    db = tmp_path / 'anthias.db'
    if db_exists:
        db.touch()
    log = tmp_path / 'calls'
    stub_dir = tmp_path / 'bin'
    stub_dir.mkdir()
    stub = stub_dir / 'python'
    # argv: -m anthias_server.manage <command> ...
    stub.write_text(
        '#!/bin/bash\n'
        'echo "$3" >> "$CALL_LOG"\n'
        'case " $FAILING " in *" $3 "*) exit 1 ;; esac\n'
    )
    stub.chmod(0o755)
    # The script runs without ``set -e``, so the step's own exit status
    # is not what decides whether uvicorn starts; only the calls are.
    subprocess.run(
        ['bash', '-c', _migration_step().replace(LIVE_DB, str(db))],
        check=False,
        capture_output=True,
        env={
            'PATH': f'{stub_dir}{os.pathsep}{os.environ["PATH"]}',
            'CALL_LOG': str(log),
            'FAILING': ' '.join(sorted(failing)),
        },
    )
    return log.read_text().split() if log.exists() else []


def test_the_step_still_targets_the_live_database() -> None:
    assert LIVE_DB in _migration_step()


@pytest.mark.parametrize(
    ('failing', 'expected'),
    [
        (set(), ['dbbackup', 'migrate']),
        # The backup just taken is the one put back.
        ({'migrate'}, ['dbbackup', 'migrate', 'dbrestore']),
        # No backup was taken, so there is nothing of this start's to
        # restore; the newest file on disk is an older one.
        ({'dbbackup'}, ['dbbackup', 'migrate']),
        ({'dbbackup', 'migrate'}, ['dbbackup', 'migrate']),
    ],
)
def test_existing_database(
    tmp_path: Path, failing: set[str], expected: list[str]
) -> None:
    assert _run(tmp_path, failing) == expected


def test_a_failed_backup_never_restores(tmp_path: Path) -> None:
    calls = _run(tmp_path, {'dbbackup', 'migrate'})

    assert 'dbrestore' not in calls


def test_new_database(tmp_path: Path) -> None:
    assert _run(tmp_path, set(), db_exists=False) == ['migrate', 'dbbackup']
