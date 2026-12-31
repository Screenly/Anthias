"""
Every compose file that runs celery beat must use the in-memory scheduler.

The default ``PersistentScheduler`` keeps its schedule in a ``shelve``
file, which on Python 3.13 is ``dbm.sqlite3``. That store raises
``dbm.sqlite3.error: locking protocol`` intermittently, and when it does
beat stops, so every periodic task (reconcile_stuck_processing, display
power, telemetry) silently stops with it. The non-balena compose file
moved to ``celery.beat.Scheduler`` for this reason, the balena templates
were missed and kept crashing on the fleet. This test keeps a revert of
the flag from passing CI.
"""

import os

import pytest
import yaml

REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), os.pardir),
)

COMPOSE_FILES = (
    'docker-compose.yml.tmpl',
    'docker-compose.balena.yml.tmpl',
    'docker-compose.balena.dev.yml.tmpl',
    'docker-compose.dev.yml',
    'docker-compose.test.yml',
)


def _celery_command(compose_file: str) -> str:
    with open(os.path.join(REPO_ROOT, compose_file)) as f:
        document = yaml.safe_load(f)
    command = document['services']['anthias-celery']['command']
    assert isinstance(command, str)
    return command


@pytest.mark.parametrize('compose_file', COMPOSE_FILES)
def test_celery_beat_uses_the_in_memory_scheduler(compose_file: str) -> None:
    command = _celery_command(compose_file).split()
    assert '-B' in command, (
        f'{compose_file}: anthias-celery no longer runs beat'
    )
    assert '--scheduler' in command, (
        f'{compose_file}: anthias-celery beat must pass '
        '--scheduler celery.beat.Scheduler'
    )
    scheduler = command[command.index('--scheduler') + 1]
    assert scheduler == 'celery.beat.Scheduler', (
        f'{compose_file}: beat scheduler is {scheduler!r}; the persistent '
        'shelve store crashes with "locking protocol" on Python 3.13'
    )
    assert '--schedule' not in command, (
        f'{compose_file}: --schedule points beat at an on-disk store'
    )
