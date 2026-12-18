"""``database`` and ``assetdir`` are stored relative to the home dir."""

import configparser
from pathlib import Path
from unittest import mock

import pytest

from anthias_server import settings as settings_module
from anthias_server.settings import AnthiasSettings


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv('HOME', str(tmp_path))
    (tmp_path / '.anthias').mkdir()
    return tmp_path


def _write_conf(home: Path, **main: str) -> None:
    lines = ['[main]'] + [f'{k} = {v}' for k, v in main.items()]
    (home / '.anthias' / 'anthias.conf').write_text('\n'.join(lines) + '\n')


def _saved(home: Path) -> configparser.ConfigParser:
    config = configparser.ConfigParser()
    config.read(home / '.anthias' / 'anthias.conf')
    return config


def test_defaults_resolve_under_home(home: Path) -> None:
    _write_conf(home)
    settings = AnthiasSettings()

    assert settings['assetdir'] == str(home / 'anthias_assets')
    assert settings['database'] == str(home / '.anthias' / 'anthias.db')


def test_save_writes_paths_relative_to_home(home: Path) -> None:
    _write_conf(home)
    AnthiasSettings().save()

    saved = _saved(home)
    assert saved.get('main', 'assetdir') == 'anthias_assets'
    assert saved.get('main', 'database') == '.anthias/anthias.db'


def test_absolute_path_from_another_install_falls_back(home: Path) -> None:
    # A config written on a pre-container install, or restored from a
    # backup of one (Sentry ANTHIAS-2H).
    _write_conf(
        home,
        assetdir='/nonexistent-home/pi/screenly_assets',
        database='/nonexistent-home/pi/.anthias/anthias.db',
    )

    with mock.patch.object(settings_module.logger, 'warning') as warning:
        settings = AnthiasSettings()

    assert settings['assetdir'] == str(home / 'anthias_assets')
    assert settings['database'] == str(home / '.anthias' / 'anthias.db')
    assert warning.call_count == 2


def test_absolute_path_that_exists_is_kept(
    home: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    mounted = tmp_path_factory.mktemp('usb') / 'media'
    mounted.mkdir()
    _write_conf(home, assetdir=str(mounted))

    settings = AnthiasSettings()
    assert settings['assetdir'] == str(mounted)

    settings.save()
    assert _saved(home).get('main', 'assetdir') == str(mounted)


def test_absolute_path_inside_home_is_kept_and_saved_relative(
    home: Path,
) -> None:
    _write_conf(home, assetdir=str(home / 'screenly_assets'))

    settings = AnthiasSettings()
    assert settings['assetdir'] == str(home / 'screenly_assets')

    settings.save()
    assert _saved(home).get('main', 'assetdir') == 'screenly_assets'


def test_missing_asset_dir_falls_back_even_if_its_parent_exists(
    home: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # /home/pi can exist while /home/pi/screenly_assets does not; the
    # uploads go into the asset dir itself, so that is what must exist.
    parent = tmp_path_factory.mktemp('pi')
    _write_conf(home, assetdir=str(parent / 'screenly_assets'))

    with mock.patch.object(settings_module.logger, 'warning'):
        settings = AnthiasSettings()

    assert settings['assetdir'] == str(home / 'anthias_assets')


def test_database_in_an_existing_dir_is_kept(
    home: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # The database file itself may not exist yet; its directory must.
    db_dir = tmp_path_factory.mktemp('db')
    _write_conf(home, database=str(db_dir / 'anthias.db'))

    assert AnthiasSettings()['database'] == str(db_dir / 'anthias.db')


def test_asset_dir_that_is_a_file_falls_back(
    home: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    not_a_dir = tmp_path_factory.mktemp('other') / 'screenly_assets'
    not_a_dir.write_text('')
    _write_conf(home, assetdir=str(not_a_dir))

    with mock.patch.object(settings_module.logger, 'warning'):
        settings = AnthiasSettings()

    assert settings['assetdir'] == str(home / 'anthias_assets')


def test_database_whose_parent_is_a_file_falls_back(
    home: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    not_a_dir = tmp_path_factory.mktemp('other') / '.anthias'
    not_a_dir.write_text('')
    _write_conf(home, database=str(not_a_dir / 'anthias.db'))

    with mock.patch.object(settings_module.logger, 'warning'):
        settings = AnthiasSettings()

    assert settings['database'] == str(home / '.anthias' / 'anthias.db')
