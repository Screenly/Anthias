"""The Django secret key is generated once and kept in anthias.conf."""

from pathlib import Path

import pytest

from anthias_server.django_project.settings import _ensure_secret_key
from anthias_server.settings import AnthiasSettings


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AnthiasSettings:
    monkeypatch.setenv('HOME', str(tmp_path))
    (tmp_path / '.anthias').mkdir()
    return AnthiasSettings()


def _key_on_disk() -> str:
    return str(AnthiasSettings().get('django_secret_key'))


def test_generates_and_saves_a_key_once(conf: AnthiasSettings) -> None:
    key = _ensure_secret_key(conf)

    assert key
    assert _key_on_disk() == key
    assert _ensure_secret_key(conf) == key


def test_keeps_an_existing_key(conf: AnthiasSettings) -> None:
    conf['django_secret_key'] = 'existing'
    conf.save()

    assert _ensure_secret_key(conf) == 'existing'


def test_unwritable_conf_uses_a_key_for_this_process(
    conf: AnthiasSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The unprivileged viewer and a root-owned anthias.conf (ANTHIAS-1).
    def refuse() -> None:
        raise PermissionError(13, 'Permission denied', conf.conf_file)

    monkeypatch.setattr(conf, 'save', refuse)

    key = _ensure_secret_key(conf)

    assert key
    assert conf['django_secret_key'] == key
    assert _key_on_disk() == ''


def test_unwritable_conf_takes_the_key_the_server_wrote(
    conf: AnthiasSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = AnthiasSettings()
    server['django_secret_key'] = 'from-the-server'
    server.save()

    def refuse() -> None:
        raise PermissionError(13, 'Permission denied', conf.conf_file)

    monkeypatch.setattr(conf, 'save', refuse)

    assert _ensure_secret_key(conf) == 'from-the-server'
