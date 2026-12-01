"""
bin/analytics_opt_out.sh, and how its answer reaches wifi-connect.

`analytics_opt_out` in anthias.conf is the one switch for reporting.
The server reads it with configparser; wifi-connect only takes
environment variables, so upgrade_containers.sh renders the script's
answer into docker-compose.yml as WIFI_CONNECT_NO_SENTRY. These tests
hold the two readings of the key together, and keep the wiring from
being dropped, which would put users back to hand-editing
docker-compose.yml after every upgrade.
"""

import configparser
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / 'bin' / 'analytics_opt_out.sh'
UPGRADE = REPO_ROOT / 'bin' / 'upgrade_containers.sh'
TEMPLATE = REPO_ROOT / 'docker-compose.yml.tmpl'


def _run(
    *args: str, home: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if home is not None:
        env['HOME'] = str(home)
    return subprocess.run(
        ['bash', str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _answer(tmp_path: Path, body: str) -> str:
    conf = tmp_path / 'anthias.conf'
    conf.write_text(body)
    result = _run(str(conf))
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize(
    'value',
    ['True', 'true', 'on', 'ON', 'yes', '1', 'True  '],
)
def test_opted_out(tmp_path: Path, value: str) -> None:
    body = f'[main]\nanalytics_opt_out = {value}\n'
    assert _answer(tmp_path, body) == 'true\n'


@pytest.mark.parametrize(
    'value',
    ['False', 'off', 'no', '0', '', 'maybe'],
)
def test_not_opted_out(tmp_path: Path, value: str) -> None:
    body = f'[main]\nanalytics_opt_out = {value}\n'
    assert _answer(tmp_path, body) == 'false\n'


@pytest.mark.parametrize(
    'body',
    [
        # Written by AnthiasSettings.save(): bools as on/off.
        '[main]\nanalytics_opt_out = on\n[viewer]\nshow_splash = on\n',
        # configparser keys are case-insensitive, and `:` is a
        # delimiter too.
        '[main]\nAnalytics_Opt_Out: yes\n',
        # CRLF from an editor on another machine.
        '[main]\r\nanalytics_opt_out = true\r\n',
        # The shipped file, with the key below a comment.
        '[main]\n; Opt-out from analytics\nanalytics_opt_out = True\n',
    ],
)
def test_matches_the_server_reading(tmp_path: Path, body: str) -> None:
    parser = configparser.ConfigParser()
    parser.read_string(body)
    assert parser.getboolean('main', 'analytics_opt_out') is True
    assert _answer(tmp_path, body) == 'true\n'


def test_only_the_main_section_counts(tmp_path: Path) -> None:
    body = '[main]\nuse_ssl = False\n[viewer]\nanalytics_opt_out = True\n'
    assert _answer(tmp_path, body) == 'false\n'


def test_a_commented_out_key_does_not_count(tmp_path: Path) -> None:
    body = '[main]\n;analytics_opt_out = True\n# analytics_opt_out = on\n'
    assert _answer(tmp_path, body) == 'false\n'


def test_a_missing_file_is_not_an_opt_out(tmp_path: Path) -> None:
    result = _run(str(tmp_path / 'absent.conf'))
    assert result.returncode == 0
    assert result.stdout == 'false\n'


def test_defaults_to_the_users_config(tmp_path: Path) -> None:
    conf_dir = tmp_path / '.anthias'
    conf_dir.mkdir()
    (conf_dir / 'anthias.conf').write_text(
        '[main]\nanalytics_opt_out = True\n'
    )
    result = _run(home=tmp_path)
    assert result.stdout == 'true\n'


def test_script_is_executable() -> None:
    """upgrade_containers.sh only calls it when it is executable."""
    assert os.access(SCRIPT, os.X_OK)


def test_template_takes_the_value_from_the_upgrade() -> None:
    body = TEMPLATE.read_text()
    service = body.split('  anthias-wifi-connect:\n', 1)[1]
    service = service.split('\n  redis:\n', 1)[0]
    assert '- WIFI_CONNECT_NO_SENTRY=${WIFI_CONNECT_NO_SENTRY}' in service


def test_upgrade_exports_it_before_rendering() -> None:
    lines = UPGRADE.read_text().splitlines()
    exports = [
        i
        for i, line in enumerate(lines)
        if re.match(r'^\s*export WIFI_CONNECT_NO_SENTRY\b', line)
    ]
    render = next(
        i
        for i, line in enumerate(lines)
        if 'docker-compose.yml.tmpl' in line and line.startswith('cat ')
    )
    assert exports, 'WIFI_CONNECT_NO_SENTRY is never exported'
    assert max(exports) < render, (
        'WIFI_CONNECT_NO_SENTRY is exported after envsubst renders '
        'docker-compose.yml, so the portal would see an empty value'
    )
