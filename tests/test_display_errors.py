"""Display control failures reach the operator in plain words.

Each cause is raised by a real or simulated failure in the viewer and
followed to every page that shows it. None may carry the text of an OS
or library error, which only the viewer's log keeps.
"""

import errno
import html
import json
import logging
import re
import socket
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse

import anthias_viewer as viewer
from anthias_server.lib import (
    cec,
    cec_client,
    diagnostics,
    display_backend,
    display_config,
    display_errors,
    display_telemetry,
    necpd,
)
from anthias_server.lib.display_errors import Cause
from anthias_server.settings import settings

necpd_native = pytest.importorskip('anthias_native.necpd')
samsung_native = pytest.importorskip('anthias_native.samsung')
lg_native = pytest.importorskip('anthias_native.lg')

BACKENDS: dict[str, Any] = {
    'nec': display_backend.NecBackend(),
    'samsung': display_backend.SamsungBackend(),
    'lg': display_backend.LgBackend(),
    'cec': display_backend.CecBackend(),
}
NATIVE = {
    'nec': (necpd_native, 'Nec'),
    'samsung': (samsung_native, 'Samsung'),
    'lg': (lg_native, 'Lg'),
}
USB = '/dev/ttyUSB0'
LAN = 'tcp://192.0.2.10'

#: Text only an OS or library error, or a bug, would put in a message.
RAW = re.compile(
    r'os error|errno|exception|traceback|i/o error|no such file|timed out|'
    r'within the timeout|0x[0-9a-f]|permission denied|resource busy|tcp://|'
    r'\bNone\b|RAW',
    re.IGNORECASE,
)

ID_NAMES = {'nec': 'Monitor ID', 'samsung': 'Display ID', 'lg': 'Set ID'}
#: The only causes a wrong ID can lead to.
ID_CAUSES = {Cause.NO_REPLY, Cause.SETTINGS_INVALID}


def _native(
    backend: str,
    suffix: str,
    number: int | None = None,
    command: str | None = 'power',
    code: int | None = None,
) -> Exception:
    """An exception as the Rust bindings raise it."""
    module, prefix = NATIVE[backend]
    exc: Exception = getattr(module, f'{prefix}{suffix}')(
        f'I/O error: RAW (os error {number})'
    )
    vars(exc).update(command=command, code=code)
    if number is not None:
        exc.__cause__ = OSError(number, 'RAW')
    return exc


@pytest.fixture(autouse=True)
def _quiet() -> Iterator[None]:
    with (
        mock.patch.dict(
            settings.data,
            {
                'display_control': 'auto',
                'nec_display_target': '',
                'nec_monitor_id': '1',
                'samsung_display_target': '',
                'samsung_display_id': '0',
                'lg_display_target': '',
                'lg_set_id': '1',
            },
        ),
        mock.patch.object(display_telemetry, 'report'),
        mock.patch.object(viewer, 'load_settings'),
    ):
        yield


def _reply(handler: Any, *args: Any) -> dict[str, Any]:
    """What the viewer sends back, through JSON as on the wire."""
    with mock.patch.object(viewer, 'reply_sender') as sender:
        handler('corr', *args)
    ((_, payload),) = [c.args for c in sender.send.call_args_list]
    return dict(json.loads(json.dumps(payload)))


def _pages(client: Client, backend: str) -> dict[str, str]:
    """The message on each page that shows a display-control error, for
    the failure the active viewer backend now has."""
    shown: dict[str, str] = {}
    store: dict[str, str] = {}
    redis = mock.MagicMock()
    redis.set.side_effect = lambda key, value, **_: store.update({key: value})
    redis.get.side_effect = store.get

    def text(response: Any, marker: str) -> str:
        page = html.unescape(response.content.decode())
        page = page.split(marker, 1)[1]
        page = re.sub(r'<[^>]+>', ' ', page.split('</section>', 1)[0])
        return ' '.join(page.split())

    def ask(command: str, _timeout: int) -> dict[str, Any]:
        return _reply(viewer.commands[command])

    with (
        mock.patch.object(
            display_backend, 'active', return_value=BACKENDS[backend]
        ),
        mock.patch.object(cec_client, '_ask', side_effect=ask),
        mock.patch.object(cec_client, 'available', return_value=True),
        mock.patch.object(cec_client, 'backend', return_value=backend),
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=redis
        ),
        mock.patch('anthias_server.app.page_context._redis', redis),
        mock.patch('anthias_server.app.views.get_display_power'),
    ):
        result = json.loads(json.dumps(viewer._display_test_result()))
        with mock.patch.object(cec_client, 'test_result', return_value=result):
            shown['connection test'] = text(
                client.get(
                    reverse(
                        'anthias_app:settings_display_test',
                        args=[uuid.uuid4(), 9999999999],
                    )
                ),
                'app-alert__body',
            )
        response = client.post(
            reverse('anthias_app:settings_display_power', args=['on'])
        )
        (toast,) = [str(m) for m in get_messages(response.wsgi_request)]
        shown['power button'] = toast
        store['display_power'] = str(diagnostics.get_display_power())
        shown['settings'] = text(
            client.get(reverse('anthias_app:settings')),
            'The last display check failed',
        )
        shown['system info'] = text(
            client.get(reverse('anthias_app:system_info')), 'Display Power'
        )
    return shown


#: cause, how the binding fails, and the target it was using.
FAILURES: list[tuple[Cause, dict[str, Any], str]] = [
    (Cause.PORT_MISSING, {'number': errno.ENOENT, 'command': None}, USB),
    (Cause.PORT_MISSING, {'number': errno.EIO}, USB),
    (Cause.PORT_DENIED, {'number': errno.EACCES, 'command': None}, USB),
    (Cause.PORT_BUSY, {'number': errno.EBUSY, 'command': None}, USB),
    (Cause.NOT_SERIAL, {'number': errno.ENOTTY, 'command': None}, USB),
    (Cause.CONNECTION_LOST, {}, USB),
    (Cause.UNREACHABLE, {'number': errno.EHOSTUNREACH, 'command': None}, LAN),
    (Cause.UNREACHABLE, {'suffix': 'TimeoutError', 'command': None}, LAN),
    (Cause.HOST_UNKNOWN, {'command': None}, LAN),
    (Cause.REFUSED, {'number': errno.ECONNREFUSED, 'command': None}, LAN),
    (Cause.CONNECTION_LOST, {'number': errno.ECONNRESET}, LAN),
    (Cause.CONNECTION_LOST, {}, LAN),
    (Cause.NO_REPLY, {'suffix': 'TimeoutError'}, USB),
    (Cause.NO_REPLY, {'suffix': 'TimeoutError'}, LAN),
    (Cause.UNEXPECTED_REPLY, {'suffix': 'ProtocolError'}, USB),
    (Cause.UNEXPECTED_REPLY, {'suffix': 'ProtocolError'}, LAN),
    (Cause.REJECTED, {'suffix': 'NotSupportedError', 'code': 1}, USB),
    (Cause.UNKNOWN, {'suffix': 'PanicError'}, USB),
    (Cause.UNKNOWN, {'number': errno.EMFILE, 'command': None}, USB),
]


@pytest.mark.django_db
@pytest.mark.parametrize('backend', ['nec', 'samsung', 'lg'])
@pytest.mark.parametrize(('cause', 'failure', 'target'), FAILURES)
def test_every_page_explains_the_failure(
    client: Client,
    caplog: pytest.LogCaptureFixture,
    backend: str,
    cause: Cause,
    failure: dict[str, Any],
    target: str,
) -> None:
    if backend == 'lg' and target == LAN:
        pytest.skip('LG displays have no network control')
    settings[display_config.TARGET_KEYS[backend]] = target
    exc = _native(backend, **{'suffix': 'TransportError', **failure})
    module, _ = NATIVE[backend]
    with (
        mock.patch.object(module, 'display_power_status', side_effect=exc),
        mock.patch.object(module, 'display_set_power', side_effect=exc),
        caplog.at_level(logging.INFO),
    ):
        assert display_errors.classify(backend, exc) is cause
        pages = _pages(client, backend)

    expected = display_errors.describe(backend, cause, target)
    for page, message in pages.items():
        assert expected.problem in message, page
        assert expected.hint in message, page
        assert not RAW.search(message.split('Control in use')[0]), page
        for name in ('Set ID', 'Monitor ID', 'Display ID', 'display ID'):
            assert (name in f'{expected}') == (
                cause in ID_CAUSES and name == ID_NAMES[backend]
            )
    # The original is still there for whoever reads the log.
    assert 'RAW' in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('target', 'cause'),
    [
        (LAN, Cause.SECURED),
        ('tcp://4821@192.0.2.10', Cause.PIN_ADDRESS),
        ('4821@192.0.2.10', Cause.PIN_ADDRESS),
    ],
)
def test_samsung_secured_protocol(
    client: Client,
    caplog: pytest.LogCaptureFixture,
    target: str,
    cause: Cause,
) -> None:
    settings['samsung_display_target'] = target
    exc = samsung_native.SamsungSecuredProtocolError(f'RAW {target}')
    with (
        mock.patch.object(
            samsung_native, 'display_power_status', side_effect=exc
        ),
        mock.patch.object(
            samsung_native, 'display_set_power', side_effect=exc
        ),
        caplog.at_level(logging.INFO),
    ):
        pages = _pages(client, 'samsung')
    expected = display_errors.describe('samsung', cause, target)
    assert 'Secured Protocol off' in expected.hint
    for page, message in pages.items():
        assert expected.problem in message, page
        assert '4821' not in message, page
        assert not RAW.search(message.split('Control in use')[0]), page
    assert 'RAW' in caplog.text
    assert '4821' not in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize('backend', ['nec', 'samsung', 'lg'])
def test_a_display_that_is_not_set_up(client: Client, backend: str) -> None:
    with mock.patch.object(necpd, 'detect', return_value={}):
        pages = _pages(client, backend)
    expected = display_errors.describe(backend, Cause.NOT_CONFIGURED)
    for page, message in pages.items():
        assert expected.problem in message, page
        assert not RAW.search(message.split('Control in use')[0]), page


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('number', 'problem'),
    [
        (errno.ENODEV, "Can't find the HDMI-CEC adapter."),
        (errno.EACCES, "isn't allowed to use the HDMI-CEC adapter."),
        (errno.EFAULT, 'Something went wrong'),
        (errno.ETIMEDOUT, "didn't reply over HDMI-CEC."),
    ],
)
def test_cec_failures_are_explained_too(
    client: Client, number: int, problem: str
) -> None:
    exc = OSError(number, 'RAW')
    with (
        mock.patch.object(cec, 'power_status', side_effect=exc),
        mock.patch.object(cec, 'set_power', side_effect=exc),
    ):
        pages = _pages(client, 'cec')
    for page, message in pages.items():
        assert problem in message, page
        assert not RAW.search(message.split('Control in use')[0]), page


# ---------------------------------------------------------------------------
# The real bindings, failing for real
# ---------------------------------------------------------------------------


class Peer:
    """A TCP server that answers every connection with ``reply``, or
    stays silent."""

    def __init__(self, reply: bytes = b'', hang_up: bool = False) -> None:
        self.reply = reply
        self.hang_up = hang_up
        self.sock = socket.create_server(('127.0.0.1', 0))
        self.target = f'tcp://127.0.0.1:{self.sock.getsockname()[1]}'
        self.open: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.open.append(conn)
            try:
                conn.recv(64)
                conn.sendall(self.reply)
            except OSError:
                pass
            if self.hang_up:
                conn.close()

    def close(self) -> None:
        self.sock.close()
        for conn in self.open:
            conn.close()


def _cause(backend: str, target: str) -> str:
    settings[display_config.TARGET_KEYS[backend]] = target
    with (
        mock.patch.object(
            display_backend, 'active', return_value=BACKENDS[backend]
        ),
        mock.patch.object(necpd, 'TIMEOUT_MS', 150),
        mock.patch('anthias_server.lib.vendor_display.TIMEOUT_MS', 150),
    ):
        return str(_reply(viewer._reply_cec_status)['error'])


@pytest.mark.parametrize('backend', ['nec', 'samsung', 'lg'])
def test_real_serial_failures(backend: str, tmp_path: Path) -> None:
    assert _cause(backend, '/dev/ttyUSB99') == Cause.PORT_MISSING
    plain = tmp_path / 'file'
    plain.touch()
    assert _cause(backend, str(plain)) == Cause.NOT_SERIAL


@pytest.mark.parametrize('backend', ['nec', 'samsung'])
def test_real_network_failures(backend: str) -> None:
    with socket.create_server(('127.0.0.1', 0)) as gone:
        port = gone.getsockname()[1]
    assert _cause(backend, f'tcp://127.0.0.1:{port}') == Cause.REFUSED
    silent = Peer()
    assert _cause(backend, silent.target) == Cause.NO_REPLY
    silent.close()
    closing = Peer(hang_up=True)
    assert _cause(backend, closing.target) == Cause.CONNECTION_LOST
    closing.close()
    wrong = Peer(reply=b'HTTP/1.1 400 Bad Request\r\n\r\n' * 4)
    assert _cause(backend, wrong.target) in (
        Cause.UNEXPECTED_REPLY,
        Cause.NO_REPLY,
    )
    wrong.close()


@pytest.mark.parametrize('backend', ['nec', 'samsung'])
def test_real_unknown_host(backend: str) -> None:
    with mock.patch.object(necpd, 'TIMEOUT_MS', 2000):
        assert _cause(backend, 'tcp://no such host') == Cause.HOST_UNKNOWN


def test_real_secured_protocol() -> None:
    peer = Peer(reply=b'MDCSTART<<TLS>>')
    assert _cause('samsung', peer.target) == Cause.SECURED
    peer.close()
    assert _cause('samsung', 'tcp://4821@127.0.0.1') == Cause.PIN_ADDRESS


@pytest.mark.parametrize('backend', ['samsung', 'lg'])
def test_an_invalid_id_is_named(backend: str) -> None:
    settings[display_config.ID_KEYS[backend]] = '999'
    assert _cause(backend, USB) == Cause.SETTINGS_INVALID
    problem = display_errors.describe(backend, Cause.SETTINGS_INVALID, USB)
    assert display_config.ID_NAMES[backend] in problem.hint


# ---------------------------------------------------------------------------
# Wording
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('backend', ['nec', 'samsung', 'lg', 'cec', 'none'])
@pytest.mark.parametrize('target', ['', USB, '/dev/ttyAMA0', LAN])
@pytest.mark.parametrize('cause', [*Cause, 'boom RAW (os error 2)', ''])
def test_messages_are_whole_sentences(
    backend: str, target: str, cause: str
) -> None:
    message = display_errors.describe(backend, cause, target)
    assert not RAW.search(str(message))
    for part in (message.problem, message.hint):
        assert part[0].isupper() or part.startswith('/dev/')
        assert part.endswith('.')
        assert not re.search(r'\ba LG\b|\ban (Samsung|Sharp)\b', part)


@pytest.mark.parametrize('target', [USB, LAN])
@pytest.mark.parametrize(
    ('backend', 'brand'),
    [('nec', 'a Sharp/NEC'), ('samsung', 'a Samsung'), ('lg', 'an LG')],
)
def test_an_unexpected_reply_names_the_brand(
    backend: str, brand: str, target: str
) -> None:
    message = display_errors.describe(backend, Cause.UNEXPECTED_REPLY, target)
    assert f'not the way {brand} display does.' in message.problem


def test_a_missing_adapter_says_which_and_what_to_do() -> None:
    message = str(display_errors.describe('lg', Cause.PORT_MISSING, USB))
    assert message == (
        "Can't find the serial adapter at /dev/ttyUSB0. Check that it's "
        'plugged in, then choose it again under Settings → Display '
        'control.'
    )


@pytest.mark.parametrize('directory', ['/dev/serial', '/dev//serial'])
def test_an_adapter_serial_number_is_not_sent_or_shown(
    directory: str,
) -> None:
    settings['lg_display_target'] = f'{directory}/by-id/usb-FTDI_A50285BI'
    exc = _native('lg', 'TransportError', number=errno.ENOENT)
    reply = display_errors.failure('lg', exc)
    assert reply['error'] == Cause.PORT_MISSING
    assert 'A50285BI' not in str(reply)
    assert str(display_errors.from_reply(reply)).startswith(
        "Can't find the serial adapter at /dev/serial/by-id."
    )


def test_a_bare_nec_address_is_a_network_address() -> None:
    settings['nec_display_target'] = '192.0.2.10'
    exc = _native('nec', 'TransportError', number=errno.EHOSTUNREACH)
    reply = display_errors.failure('nec', exc)
    assert str(display_errors.from_reply(reply)).startswith(
        "Can't reach a display at 192.0.2.10."
    )


@pytest.mark.parametrize(
    ('backend', 'native'), [('samsung', samsung_native), ('lg', lg_native)]
)
def test_a_bare_name_is_a_port_to_samsung_and_lg(
    backend: str, native: Any
) -> None:
    """The real bindings open it as a file, unlike necpd."""
    settings[display_config.TARGET_KEYS[backend]] = 'ttyNOPE0'
    with pytest.raises(Exception) as info:
        native.display_power_status('ttyNOPE0', timeout_ms=150)
    reply = display_errors.failure(backend, info.value)
    assert str(display_errors.from_reply(reply)).startswith(
        "Can't find the serial port ttyNOPE0."
    )


def test_redact_drops_a_pin() -> None:
    assert display_errors.redact('bad target "4821@192.0.2.10"') == (
        'bad target "****@192.0.2.10"'
    )
    assert display_errors.redact('tcp://48/21@192.0.2.10') == (
        'tcp://****@192.0.2.10'
    )
    assert display_errors.redact('no host in tcp://4821@') == (
        'no host in tcp://****@'
    )


def test_a_silent_viewer_and_a_busy_one() -> None:
    silent = cec_client.ViewerUnavailableError('viewer RAW 15000ms')
    busy = cec_client.ViewerBusyError('RAW')
    assert "isn't responding" in silent.message()
    assert 'already talking to the display' in busy.message()
    assert not RAW.search(silent.message() + busy.message())
