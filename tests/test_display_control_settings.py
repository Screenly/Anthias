"""Display control set up from the web UI: what is valid, the ports
offered, the settings section, the connection test, the v2 API fields,
and how the viewer applies a change without a restart.
"""

import re
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse
from rest_framework.test import APIClient

import anthias_viewer as viewer
from anthias_common.errors import ReplyTimeoutError
from anthias_server.app import display_control
from anthias_server.lib import (
    cec,
    cec_client,
    display_backend,
    display_config,
    samsung,
    serial_ports,
)
from anthias_server.settings import ReplyCollector, ViewerPublisher, settings

DEFAULTS = {
    'display_control': 'auto',
    'nec_display_target': '',
    'nec_monitor_id': '1',
    'samsung_display_target': '',
    'samsung_display_id': '0',
    'lg_display_target': '',
    'lg_set_id': '1',
}
LIB = Path(__file__).parents[1] / 'bin' / 'lib' / 'viewer' / 'common.sh'


@pytest.fixture(autouse=True)
def save() -> Iterator[mock.MagicMock]:
    """``settings.save``, with the default display settings."""
    with (
        mock.patch.dict(settings.data, {**DEFAULTS, 'nec_clock_sync': True}),
        mock.patch.object(settings, 'load'),
        mock.patch.object(settings, 'save') as save,
    ):
        yield save


@pytest.fixture
def ports(tmp_path: Path) -> Iterator[Path]:
    """A sysfs with a USB adapter, a board UART, a spare ttyS and a
    console."""
    usb = tmp_path / 'devices' / 'usb1' / '1-1'
    (usb / '1-1:1.0' / 'ttyUSB0').mkdir(parents=True)
    (usb / 'product').write_text('FT232R USB UART\n')
    (usb / 'manufacturer').write_text('FTDI\n')
    root = tmp_path / 'tty'
    for name, kind in (
        ('ttyUSB0', None),
        ('ttyAMA0', '3'),
        ('ttyS0', '0'),
        ('ttyS4', '4'),
        ('tty1', None),
    ):
        (root / name).mkdir(parents=True)
        (root / name / 'dev').write_text(f'188:{len(name)}\n')
        if kind is not None:
            (root / name / 'type').write_text(f'{kind}\n')
        device = usb / '1-1:1.0' / 'ttyUSB0' if 'USB' in name else tmp_path
        (root / name / 'device').symlink_to(device)
    with mock.patch.object(serial_ports, 'SYS_CLASS_TTY', root):
        yield root


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('key', 'value', 'stored'),
    [
        ('samsung_display_target', '192.0.2.10', 'tcp://192.0.2.10'),
        (
            'samsung_display_target',
            ' tcp://192.0.2.10:1515/ ',
            'tcp://192.0.2.10:1515',
        ),
        ('nec_display_target', '[2001:db8::1]:7142', None),
        ('nec_display_target', 'lobby-display.example', None),
        ('lg_display_target', '/dev/ttyUSB0', '/dev/ttyUSB0'),
        ('nec_monitor_id', 'ALL', 'all'),
        ('nec_monitor_id', 'c', 'C'),
        ('nec_monitor_id', '100', '100'),
        ('samsung_display_id', '007', '7'),
        ('samsung_display_id', '', '0'),
        ('lg_set_id', '99', '99'),
    ],
)
def test_validate_accepts(key: str, value: str, stored: str | None) -> None:
    clean = display_config.validate({key: value}, DEFAULTS)
    assert clean[key] == (stored or f'tcp://{value}')


@pytest.mark.parametrize(
    ('key', 'value'),
    [
        ('samsung_display_target', '192.0.2.300'),
        ('samsung_display_target', 'tcp://'),
        ('samsung_display_target', '192.0.2.10:0'),
        ('samsung_display_target', '192.0.2.10:70000'),
        ('samsung_display_target', '192.0.2.10:00008080123'),
        ('samsung_display_id', '000001999'),
        ('samsung_display_target', 'a b'),
        ('samsung_display_target', '/dev/../etc/passwd'),
        ('samsung_display_target', '/etc/passwd'),
        ('nec_display_target', '[fe80::1%eth0]'),
        ('nec_display_target', '/dev/tty%USB0'),
        ('lg_display_target', '192.0.2.10'),
        ('lg_display_target', '/dev/serial/by-id/usb-FTDI_X-if00-port0'),
        ('lg_display_target', '/dev//serial/by-id/usb-FTDI_X-if00-port0'),
        ('lg_display_target', '/dev/./serial/by-id/usb-FTDI_X-if00-port0'),
        ('nec_monitor_id', '0'),
        ('nec_monitor_id', 'K'),
        ('samsung_display_id', '254'),
        ('samsung_display_id', '-1'),
        ('samsung_display_id', '²'),
        ('lg_set_id', '100'),
        ('display_control', 'sony'),
    ],
)
def test_validate_rejects(key: str, value: str) -> None:
    with pytest.raises(display_config.DisplayConfigError) as info:
        display_config.validate({key: value}, DEFAULTS)
    assert list(info.value.errors) == [key]


@pytest.mark.parametrize('target', ['tcp://4821@192.0.2.10', '4821@'])
def test_validate_refuses_a_pin_without_repeating_it(target: str) -> None:
    with pytest.raises(
        display_config.DisplayConfigError, match='Secured Protocol'
    ) as info:
        display_config.validate({'samsung_display_target': target}, DEFAULTS)
    assert '4821' not in str(info.value)


@pytest.mark.django_db
@pytest.mark.parametrize('scheme', ['tcp://', ''])
def test_a_pin_in_the_configuration_file_is_not_shown(
    client: Client, scheme: str
) -> None:
    settings['samsung_display_target'] = f'{scheme}48/21@192.0.2.10'
    body = APIClient().get(reverse('api:device_settings_v2')).data
    assert body['samsung_display_target'] == f'{scheme}192.0.2.10'
    page = client.get(reverse('anthias_app:settings')).content.decode()
    assert '192.0.2.10' in page
    assert '48/21' not in page


@pytest.mark.django_db
@pytest.mark.parametrize('scheme', ['tcp://', 'TCP://', ''])
def test_a_refused_pin_is_not_repeated_in_the_form(
    client: Client, scheme: str
) -> None:
    page = client.post(
        reverse('anthias_app:settings_display_control'),
        {
            'display_control': 'samsung',
            'samsung_connection': 'custom',
            'samsung_address': f'{scheme}4821@192.0.2.10',
            'samsung_id': '0',
            'action': 'save',
        },
        follow=True,
    ).content.decode()
    assert 'Leave the PIN out' in page
    assert '4821' not in page


@pytest.mark.parametrize('mode', ['samsung', 'lg'])
def test_a_forced_vendor_needs_a_target(mode: str) -> None:
    with pytest.raises(display_config.DisplayConfigError) as info:
        display_config.validate({'display_control': mode}, DEFAULTS)
    assert list(info.value.errors) == [display_config.TARGET_KEYS[mode]]


def test_hidden_fields_do_not_block_a_save() -> None:
    clean = display_config.validate(
        {'display_control': 'cec', 'lg_set_id': 'nope'}, DEFAULTS
    )
    assert clean['display_control'] == 'cec'
    assert clean['lg_set_id'] == '1'


def test_malformed_samsung_target_error_hides_the_pin() -> None:
    """A target written by hand into anthias.conf skips validation."""
    pytest.importorskip('anthias_native.samsung')
    settings['samsung_display_target'] = 'tcp://4821@'
    with pytest.raises(samsung.SamsungConfigurationError) as info:
        samsung.power_status()
    assert '4821' not in str(info.value)


# ---------------------------------------------------------------------------
# Serial ports
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures('ports')
def test_list_ports_names_usable_ports_usb_first() -> None:
    assert [port.label for port in serial_ports.list_ports()] == [
        '/dev/ttyUSB0 (FTDI FT232R USB UART)',
        '/dev/ttyAMA0 (built-in serial port)',
        '/dev/ttyS4 (built-in serial port)',
    ]


def test_list_ports_without_sysfs(tmp_path: Path) -> None:
    with mock.patch.object(serial_ports, 'SYS_CLASS_TTY', tmp_path / 'no'):
        assert serial_ports.list_ports() == []


def _sync_ports(sys_tty: Path, dev: Path) -> str:
    # Creating device nodes takes root, so the nodes here are files
    # holding their numbers.
    script = f"""
        source "{LIB}"
        viewer_node_numbers() {{ cat "$1" 2>/dev/null; }}
        mknod() {{ echo "$5:$6" > "$3"; echo "mknod $*"; }}
        chgrp() {{ echo "chgrp $*"; }}
        VIEWER_SYS_TTY="{sys_tty}" VIEWER_DEV="{dev}" viewer_sync_serial_ports
    """
    return subprocess.run(
        ['bash', '-c', script],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    ).stdout


def test_viewer_container_follows_the_serial_ports(
    ports: Path, tmp_path: Path
) -> None:
    dev = tmp_path / 'dev'
    dev.mkdir()
    (dev / 'ttyUSB0').write_text('188:9\n')
    (dev / 'ttyUSB3').write_text('188:3\n')
    (dev / 'ttyS0').write_text('4:64\n')
    out = _sync_ports(ports, dev)
    # Renumbered, plugged in since the start, unplugged, left alone.
    assert (dev / 'ttyUSB0').read_text() == '188:7\n'
    assert (dev / 'ttyAMA0').exists()
    assert not (dev / 'ttyUSB3').exists()
    assert (dev / 'ttyS0').read_text() == '4:64\n'
    assert f'chgrp dialout {dev}/ttyUSB0' in out
    assert sorted(p.name for p in dev.iterdir()) == [
        'ttyAMA0',
        'ttyS0',
        'ttyS4',
        'ttyUSB0',
    ]
    assert 'mknod' not in _sync_ports(ports, dev)


def test_viewer_node_numbers_are_decimal() -> None:
    out = subprocess.run(
        ['bash', '-c', f'source "{LIB}"; viewer_node_numbers /dev/null'],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    ).stdout
    assert out.strip() == '1:3'


# ---------------------------------------------------------------------------
# The settings section
# ---------------------------------------------------------------------------

FORM = {
    'display_control': 'samsung',
    'nec_connection': '',
    'nec_id': '1',
    'samsung_connection': 'custom',
    'samsung_address': '192.0.2.10',
    'samsung_id': '3',
    'lg_connection': '',
    'lg_id': '1',
    'nec_clock_sync': 'on',
}
HTMX = {'HX-Request': 'true'}


def _save(client: Client, htmx: bool = True, **fields: str) -> Any:
    return client.post(
        reverse('anthias_app:settings_display_control'),
        data={**FORM, **fields},
        headers=HTMX if htmx else {},
    )


@pytest.fixture
def publisher() -> Iterator[mock.MagicMock]:
    instance = mock.MagicMock()
    with (
        mock.patch.object(
            ViewerPublisher, 'get_instance', return_value=instance
        ),
    ):
        yield instance


@pytest.mark.django_db
@pytest.mark.usefixtures('ports')
def test_settings_page_offers_ports_and_displays(client: Client) -> None:
    settings['samsung_display_target'] = 'tcp://192.0.2.10'
    settings['lg_display_target'] = '/dev/ttyUSB0'
    page = client.get(reverse('anthias_app:settings')).content.decode()
    assert '<h2>Display control</h2>' in page
    assert 'aria-describedby="display-mode-hint"' in page
    assert 'id="display-mode-hint"' in page
    assert 'aria-describedby="nec_hint"' in page
    assert 'id="nec_hint"' in page
    assert '<option value="/dev/ttyUSB0" selected>' in page
    assert 'value="tcp://192.0.2.10"' in page
    assert 'FTDI FT232R USB UART' in page


@pytest.mark.django_db
def test_hidden_elements_have_no_id(client: Client) -> None:
    """htmx puts back the style attribute of an element that keeps its
    id across a swap, which shows what x-show had hidden."""
    page = client.get(reverse('anthias_app:settings')).content.decode()
    section = page.split('id="display-control"', 1)[1]
    section = section.split('id="display-control-test"', 1)[0]
    hidden = [
        tag for tag in re.findall(r'<[a-z][^>]*>', section) if 'x-show' in tag
    ]
    assert hidden
    assert not [tag for tag in hidden if re.search(r'\sid=', tag)]


@pytest.mark.django_db
def test_save_stores_the_settings_and_tells_the_viewer(
    client: Client, publisher: mock.MagicMock, save: mock.MagicMock
) -> None:
    response = _save(client)
    assert response.status_code == 200
    assert 'were saved' in response.headers['HX-Trigger']
    assert settings['display_control'] == 'samsung'
    assert settings['samsung_display_target'] == 'tcp://192.0.2.10'
    assert settings['samsung_display_id'] == '3'
    save.assert_called_once()
    publisher.send_to_viewer.assert_called_once_with('reload')


def _clock_switch(page: str) -> str:
    match = re.search(r'<input[^>]*id="nec_clock_sync"[^>]*>', page)
    assert match is not None
    return match.group(0)


@pytest.mark.django_db
def test_the_clock_switch_is_on_by_default(client: Client) -> None:
    with mock.patch(
        'anthias_server.django_project.settings.resolve_time_zone',
        return_value='America/New_York',
    ):
        page = client.get(reverse('anthias_app:settings')).content.decode()
    switch = _clock_switch(page)
    assert ' checked' in switch
    assert 'name="nec_clock_sync"' in switch
    assert 'aria-describedby="nec_clock_sync_hint"' in switch
    assert (
        '<label class="app-setting-row__label" for="nec_clock_sync">' in page
    )
    assert "this player's time (America/New_York)" in page


@pytest.mark.django_db
@pytest.mark.parametrize(('posted', 'stored'), [('on', True), (None, False)])
def test_save_stores_the_clock_switch(
    client: Client,
    publisher: mock.MagicMock,
    posted: str | None,
    stored: bool,
) -> None:
    form = {**FORM, 'display_control': 'nec'}
    del form['nec_clock_sync']
    if posted is not None:
        form['nec_clock_sync'] = posted
    response = client.post(
        reverse('anthias_app:settings_display_control'),
        data=form,
        headers=HTMX,
    )
    assert response.status_code == 200
    assert settings['nec_clock_sync'] is stored
    assert (' checked' in _clock_switch(response.content.decode())) is stored
    publisher.send_to_viewer.assert_called_once_with('reload')


@pytest.mark.django_db
def test_a_rejected_save_keeps_the_clock_switch_as_submitted(
    client: Client, publisher: mock.MagicMock
) -> None:
    form = {**FORM, 'samsung_id': '999'}
    del form['nec_clock_sync']
    page = client.post(
        reverse('anthias_app:settings_display_control'),
        data=form,
        headers=HTMX,
    ).content.decode()
    assert 'Nothing was saved.' in page
    assert ' checked' not in _clock_switch(page)
    assert settings['nec_clock_sync'] is True


@pytest.mark.django_db
def test_save_without_htmx_redirects(
    client: Client, publisher: mock.MagicMock
) -> None:
    response = _save(client, htmx=False)
    assert response.status_code == 302
    publisher.send_to_viewer.assert_called_once_with('reload')


@pytest.mark.django_db
@pytest.mark.parametrize('htmx', [True, False])
@pytest.mark.parametrize(
    ('fields', 'message'),
    [
        ({'samsung_address': '192.0.2.300'}, 'is not a network address'),
        ({'samsung_address': ' '}, 'Enter an address.'),
        ({'samsung_id': '999'}, 'must be a number from 0 to 253'),
        ({'samsung_connection': ''}, 'display is connected'),
        ({'display_control': 'sony'}, 'not a display control option'),
    ],
)
def test_rejected_settings_are_explained_and_not_saved(
    client: Client,
    publisher: mock.MagicMock,
    save: mock.MagicMock,
    htmx: bool,
    fields: dict[str, str],
    message: str,
) -> None:
    page = _save(client, htmx=htmx, **fields).content.decode()
    assert 'Nothing was saved.' in page
    assert message in page
    assert {key: settings[key] for key in DEFAULTS} == DEFAULTS
    save.assert_not_called()
    publisher.send_to_viewer.assert_not_called()


@pytest.mark.django_db
def test_connection_test_polls_until_the_viewer_answers(
    client: Client, publisher: mock.MagicMock
) -> None:
    page = _save(client, action='test').content.decode()
    command = publisher.send_to_viewer.call_args.args[0]
    name, _, test_id = command.partition('&')
    assert name == 'display_test'
    assert 'Testing the connection' in page
    url = page.split('id="display-control-test"', 1)[1]
    url = url.split('hx-get="', 1)[1].split('"', 1)[0]
    assert str(uuid.UUID(test_id)) in url

    collector = mock.MagicMock()
    collector.recv_json.side_effect = [
        ReplyTimeoutError,
        {'mode': 'samsung', 'backend': 'samsung', 'status': 'on'},
    ]
    with (
        mock.patch.object(
            ReplyCollector, 'get_instance', return_value=collector
        ),
        mock.patch('anthias_server.app.views.get_display_power') as refresh,
    ):
        assert f'hx-get="{url}"' in client.get(url).content.decode()
        refresh.delay.assert_not_called()
        done = client.get(url).content.decode()
        refresh.delay.assert_called_once_with()
    assert 'The Samsung display answered' in done
    assert 'hx-get' not in done


@pytest.mark.django_db
def test_connection_test_gives_up_on_a_silent_viewer(client: Client) -> None:
    url = reverse('anthias_app:settings_display_test', args=[uuid.uuid4(), 1])
    with mock.patch.object(cec_client, 'test_result', return_value=None):
        page = client.get(url).content.decode()
    assert 'responding' in page
    assert 'hx-get' not in page


@pytest.mark.parametrize(
    ('result', 'kind', 'title'),
    [
        ({'backend': 'lg', 'status': 'standby'}, 'success', 'LG display'),
        ({'backend': 'nec', 'status': 'unknown'}, 'warning', 'Sharp/NEC'),
        ({'backend': 'cec', 'status': 'no-adapter'}, 'warning', 'No display'),
        ({'backend': 'cec', 'status': 'no-peer'}, 'warning', 'No HDMI-CEC'),
        ({'backend': 'lg', 'status': 'error'}, 'danger', 'problem'),
        ({'error': 'boom'}, 'danger', 'Something went wrong'),
    ],
)
def test_describe_test(result: dict[str, Any], kind: str, title: str) -> None:
    view = display_control.describe_test(result)
    assert view['kind'] == kind
    assert title in view['title']


@pytest.mark.parametrize('backend', ['cec', 'nec'])
@pytest.mark.parametrize(
    ('status', 'label'), [('on', 'On'), ('standby', 'Standby')]
)
def test_connection_power_labels(
    backend: str, status: str, label: str
) -> None:
    result = display_control.describe_test(
        {'backend': backend, 'status': status}
    )
    assert result['power'] == label


def test_describe_test_explains_every_status() -> None:
    for status in cec.PowerStatus:
        view = display_control.describe_test(
            {
                'mode': 'auto',
                'backend': 'cec',
                'status': str(status),
                'unanswered': {
                    'lg': {
                        'backend': 'lg',
                        'error': 'no-reply',
                        'target': '/dev/ttyUSB0',
                    }
                },
            }
        )
        assert view['automatic']
        ((label, problem),) = [tuple(i.values()) for i in view['unanswered']]
        assert label == 'LG'
        assert problem.startswith("The LG display didn't reply.")


# ---------------------------------------------------------------------------
# v2 API
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_api_reads_and_writes_the_clock_switch(
    client: Client, publisher: mock.MagicMock
) -> None:
    url = reverse('api:device_settings_v2')
    assert client.get(url).json()['nec_clock_sync'] is True
    response = client.patch(
        url, {'nec_clock_sync': False}, content_type='application/json'
    )
    assert response.status_code == 200
    assert settings['nec_clock_sync'] is False
    assert client.get(url).json()['nec_clock_sync'] is False
    publisher.send_to_viewer.assert_called_with('reload')


@pytest.mark.django_db
def test_api_reads_and_writes_the_settings(
    publisher: mock.MagicMock,
) -> None:
    api = APIClient()
    url = reverse('api:device_settings_v2')
    body = api.get(url).data
    assert {key: body[key] for key in DEFAULTS} == DEFAULTS
    response = api.patch(
        url,
        {'display_control': 'lg', 'lg_display_target': '/dev/ttyUSB0'},
        format='json',
    )
    assert response.status_code == 200
    assert settings['display_control'] == 'lg'
    assert settings['lg_display_target'] == '/dev/ttyUSB0'
    publisher.send_to_viewer.assert_called_with('reload')


@pytest.mark.django_db
def test_api_rejects_invalid_settings_before_saving_anything(
    save: mock.MagicMock,
) -> None:
    api = APIClient()
    with mock.patch('anthias_server.api.views.v2.apply_auth_settings') as auth:
        response = api.patch(
            reverse('api:device_settings_v2'),
            {'display_control': 'samsung', 'auth_backend': 'auth_basic'},
            format='json',
        )
    assert response.status_code == 400
    assert list(response.data) == ['samsung_display_target']
    auth.assert_not_called()
    save.assert_not_called()


# ---------------------------------------------------------------------------
# The viewer
# ---------------------------------------------------------------------------


class Backend:
    name = 'samsung'

    def __init__(self, status: Callable[[], cec.PowerStatus]) -> None:
        self.power_status = status

    def errors(self) -> tuple[type[Exception], ...]:
        return (samsung.SamsungBusyError,)


@pytest.fixture
def replies() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """What the viewer replied; ``_wait_for_selection`` first."""
    sent: list[tuple[str, dict[str, Any]]] = []
    with (
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(viewer, 'load_settings'),
        mock.patch.object(viewer, '_display_config_applied', None),
        mock.patch.object(display_backend, '_active', display_backend._active),
    ):
        sender.send.side_effect = lambda key, body: sent.append((key, body))
        yield sent


def _wait_for_selection() -> None:
    for thread in threading.enumerate():
        if thread.name == 'display-selection':
            thread.join(10)
    assert not viewer._display_backend_selecting.is_set()


@pytest.mark.usefixtures('replies')
def test_viewer_selects_again_only_when_the_settings_changed() -> None:
    with mock.patch.object(display_backend, 'select') as select:
        # Startup has not selected yet, and will read these settings.
        viewer._maybe_reselect_display_backend()
        select.assert_not_called()
        viewer._begin_display_selection()
        viewer._select_display_backend()
        viewer._maybe_reselect_display_backend()
        assert select.call_count == 1
        settings['display_control'] = 'cec'
        viewer._maybe_reselect_display_backend()
        _wait_for_selection()
        assert select.call_count == 2
        viewer._maybe_reselect_display_backend()
        _wait_for_selection()
        assert select.call_count == 2


@pytest.mark.usefixtures('replies')
def test_viewer_retries_a_failed_selection_on_the_next_reload() -> None:
    with mock.patch.object(
        display_backend, 'select', side_effect=RuntimeError('boom')
    ) as select:
        viewer._begin_display_selection()
        viewer._select_display_backend()
        viewer._maybe_reselect_display_backend()
        _wait_for_selection()
    assert select.call_count == 2


def test_commands_wait_until_every_selection_is_done(
    replies: list[tuple[str, dict[str, Any]]],
) -> None:
    viewer._begin_display_selection()
    viewer._begin_display_selection()
    viewer._end_display_selection()
    viewer._reply_cec_status('early')
    assert replies == [
        (
            'early',
            {'status': 'error', 'error': viewer._DISPLAY_CONTROL_STARTING},
        )
    ]
    viewer._end_display_selection()
    assert not viewer._display_backend_selecting.is_set()


@pytest.mark.parametrize('fails', [False, True])
def test_viewer_answers_a_connection_test(
    replies: list[tuple[str, dict[str, Any]]], fails: bool
) -> None:
    def status() -> cec.PowerStatus:
        if fails:
            raise samsung.SamsungBusyError('port in use')
        return cec.PowerStatus.ON

    backend = Backend(status)
    with (
        mock.patch.object(display_backend, 'select', return_value=backend),
        mock.patch.object(display_backend, 'active', return_value=backend),
    ):
        viewer.commands['display_test']('id')
        _wait_for_selection()
    ((key, body),) = replies
    assert key == 'id'
    assert body['backend'] == 'samsung'
    if fails:
        assert body['error'] == 'busy'
    else:
        assert body['status'] == 'on'


def test_auto_reports_the_displays_that_did_not_answer() -> None:
    settings['samsung_display_target'] = 'tcp://192.0.2.10'
    with (
        mock.patch.object(display_backend, '_detect', return_value={}),
        mock.patch.object(samsung, 'probe', return_value=False),
        mock.patch.object(
            samsung.display, 'probe_error', {'error': 'no-reply'}
        ),
        mock.patch.object(display_backend, '_active', display_backend._active),
    ):
        assert display_backend.select().name == 'cec'
    assert display_backend.unanswered() == {'samsung': {'error': 'no-reply'}}
