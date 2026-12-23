"""Samsung (MDC) and LG (RS-232C) display control: the Rust modules,
their Python wrappers, and how the viewer and server use them as
display-control backends.

The end-to-end tests drive the real ``anthias_native.samsung`` and
``anthias_native.lg`` extensions against fake displays: a Samsung one
speaking MDC on its LAN port, and an LG one on a pseudo-terminal, which
the serial transport opens and configures exactly like a USB adapter.
"""

import errno
import io
import json
import os
import pty
import socket
import threading
import time
import tty
from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest
from django.contrib.messages import get_messages
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from anthias_server.lib import (
    cec_client,
    diagnostics,
    display_backend,
    display_telemetry,
    lg,
    necpd,
    samsung,
)
from anthias_server.lib.cec import PowerStatus, RemoteKey

samsung_native = pytest.importorskip('anthias_native.samsung')
lg_native = pytest.importorskip('anthias_native.lg')


@pytest.fixture(autouse=True)
def _restore_active_backend() -> Iterator[None]:
    with mock.patch.object(
        display_backend, '_active', display_backend._active
    ):
        yield


@pytest.fixture
def conf() -> Iterator[dict[str, Any]]:
    values = {
        'display_control': 'auto',
        'nec_display_target': '',
        'nec_monitor_id': '1',
        'samsung_display_target': '',
        'samsung_display_id': '0',
        'lg_display_target': '',
        'lg_set_id': '1',
    }
    with mock.patch('anthias_server.settings.settings', values):
        yield values


# ---------------------------------------------------------------------------
# A fake Samsung display on its MDC LAN port
# ---------------------------------------------------------------------------


def _mdc_reply(display_id: int, ack: bool, command: int, data: bytes) -> bytes:
    body = bytes([ord('A' if ack else 'N'), command]) + data
    frame = bytes([0xFF, display_id, len(body)]) + body
    return b'\xaa' + frame + bytes([sum(frame) & 0xFF])


class FakeSamsung:
    """Answers MDC requests from ``replies``: ``command -> data`` for an
    ACK, ``command -> int`` for a NAK with that error code, or
    ``command -> None`` to stay silent. Anything else is NAKed with code
    0x01, as a model without it answers. ``banner`` is sent on connect,
    ``noise`` before each reply, and ``gap`` seconds pass before each
    byte."""

    def __init__(self, replies: dict[int, bytes | int | None]) -> None:
        self.replies = replies
        self.banner = b''
        self.noise = b''
        self.gap = 0.0
        self.requests: list[tuple[int, int, bytes]] = []
        self._stop = threading.Event()
        self._listen()

    def _listen(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def target(self) -> str:
        return f'tcp://127.0.0.1:{self.port}'

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.sendall(self.banner)
                self._handle(conn.fileno())

    def _write(self, fd: int, data: bytes) -> None:
        if not self.gap:
            os.write(fd, data)
            return
        for byte in data:
            if self._stop.wait(self.gap):
                return
            os.write(fd, bytes([byte]))

    def _handle(self, fd: int) -> None:
        buf = b''
        while True:
            try:
                chunk = os.read(fd, 256)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while len(buf) >= 5 and len(buf) >= 5 + buf[3]:
                length = buf[3]
                frame, buf = buf[: 5 + length], buf[5 + length :]
                command, display_id = frame[1], frame[2]
                data = frame[4 : 4 + length]
                self.requests.append((command, display_id, data))
                reply = self.replies.get(command, 0x01)
                if reply is None:
                    continue
                if isinstance(reply, int):
                    out = _mdc_reply(
                        display_id, False, command, bytes([reply])
                    )
                else:
                    out = _mdc_reply(display_id, True, command, reply)
                try:
                    self._write(fd, self.noise + out)
                except OSError:
                    return

    def close(self) -> None:
        self._stop.set()
        self.sock.close()


class FakeSamsungSerial(FakeSamsung):
    """The same display on its RS-232C port, here a pseudo-terminal."""

    def _listen(self) -> None:
        self.master, self.slave = pty.openpty()
        tty.setraw(self.slave)
        threading.Thread(
            target=self._handle, args=(self.master,), daemon=True
        ).start()

    @property
    def target(self) -> str:
        return os.ttyname(self.slave)

    def close(self) -> None:
        self._stop.set()
        os.close(self.master)
        os.close(self.slave)


@pytest.fixture
def samsung_display() -> Iterator[FakeSamsung]:
    display = FakeSamsung(
        {
            0x11: b'\x01',
            # Status: power on, volume 20, unmuted, HDMI1, 16:9.
            0x00: b'\x01\x14\x00\x21\x00\x00\x00',
            0x8A: b'QM55R',
            0x0B: b'SN0123456789',
        }
    )
    yield display
    display.close()


def test_samsung_native_power_round_trip(
    samsung_display: FakeSamsung,
) -> None:
    target = samsung_display.target
    assert samsung_native.display_power_status(target) == 'on'
    assert samsung_native.display_set_power(target, False) == (1, 1)
    assert samsung_display.requests[-1] == (0x11, 0, b'\x00')


@pytest.fixture(params=[FakeSamsung, FakeSamsungSerial])
def any_samsung(request: pytest.FixtureRequest) -> Iterator[FakeSamsung]:
    """A display that is on, over the LAN and over a serial port."""
    display = request.param({0x11: b'\x01'})
    yield display
    display.close()


@pytest.mark.parametrize(
    ('noise', 'gap'),
    [
        # Each part of the reply fits the timeout; all of it does not.
        pytest.param(b'', 0.1, id='slow-reply'),
        # The noise alone would take 2 s.
        pytest.param(b'\x00' * 40, 0.05, id='stray-bytes'),
    ],
)
def test_samsung_native_timeout_covers_the_whole_reply(
    any_samsung: FakeSamsung, noise: bytes, gap: float
) -> None:
    any_samsung.noise = noise
    any_samsung.gap = gap
    started = time.monotonic()
    with pytest.raises(samsung_native.SamsungTimeoutError):
        samsung_native.display_power_status(any_samsung.target, timeout_ms=450)
    assert time.monotonic() - started < 1.5


def test_samsung_native_reads_a_reply_after_stray_bytes(
    any_samsung: FakeSamsung,
) -> None:
    any_samsung.noise = b'\x00' * 5
    any_samsung.gap = 0.005
    assert samsung_native.display_power_status(any_samsung.target) == 'on'


def test_samsung_native_addresses_the_configured_display_id(
    samsung_display: FakeSamsung,
) -> None:
    samsung_native.display_power_status(samsung_display.target, display_id=7)
    assert samsung_display.requests[-1][:2] == (0x11, 7)


def test_samsung_native_nak_is_not_supported_with_its_code(
    samsung_display: FakeSamsung,
) -> None:
    samsung_display.replies[0x11] = 0x02
    with pytest.raises(samsung_native.SamsungNotSupportedError) as info:
        samsung_native.display_power_status(samsung_display.target)
    assert info.value.code == 0x02
    assert info.value.operation == 'display_power_status'
    assert info.value.command


def test_samsung_native_unreachable_target_keeps_the_errno() -> None:
    probe = socket.socket()
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()
    with pytest.raises(samsung_native.SamsungTransportError) as info:
        samsung_native.display_power_status(f'tcp://127.0.0.1:{port}')
    assert isinstance(info.value.__cause__, OSError)
    assert info.value.__cause__.errno == errno.ECONNREFUSED


def test_samsung_wrapper_uses_the_configured_target(
    conf: dict[str, Any], samsung_display: FakeSamsung
) -> None:
    conf['samsung_display_target'] = samsung_display.target
    conf['samsung_display_id'] = '3'
    assert samsung.power_status() is PowerStatus.ON
    assert samsung.set_power(True) == (1, 1)
    report = samsung.diagnostics()
    assert report['model_name'] == 'QM55R'
    assert report['serial_number'] == 'SN0123456789'
    assert report['status']['power'] == 'on'
    # Fields this display NAKs are reported, not fatal.
    assert report['errors']
    assert {request[1] for request in samsung_display.requests} == {3}


def test_samsung_without_a_target_is_not_configured(
    conf: dict[str, Any],
) -> None:
    with pytest.raises(samsung.SamsungNotConfiguredError):
        samsung.power_status()
    assert not samsung.probe()


@pytest.mark.parametrize('value', ['x', '-1', '254', '1.5'])
def test_samsung_rejects_an_invalid_display_id(
    conf: dict[str, Any], value: str
) -> None:
    conf['samsung_display_target'] = '/dev/ttyUSB0'
    conf['samsung_display_id'] = value
    with pytest.raises(samsung.SamsungConfigurationError):
        samsung.power_status()


def test_samsung_tls_targets_are_a_configuration_error(
    conf: dict[str, Any],
) -> None:
    """This build has no TLS, so a PIN target is refused up front."""
    conf['samsung_display_target'] = 'tcp://4821@127.0.0.1'
    with pytest.raises(
        samsung.SamsungConfigurationError, match='Secured Protocol'
    ) as info:
        samsung.power_status()
    assert '4821' not in str(info.value)
    assert display_telemetry.is_expected(info.value)
    assert display_telemetry.error_category(info.value) is None


def test_samsung_display_requiring_tls_is_a_configuration_error(
    conf: dict[str, Any], samsung_display: FakeSamsung
) -> None:
    """A display with Secured Protocol on greets a plain connection
    with a TLS banner."""
    samsung_display.banner = b'MDCSTART<<TLS>>'
    conf['samsung_display_target'] = samsung_display.target
    for operation in (samsung.power_status, lambda: samsung.set_power(True)):
        with pytest.raises(
            samsung.SamsungConfigurationError, match='Secured Protocol'
        ) as info:
            operation()
        assert display_telemetry.is_expected(info.value)


def test_samsung_silent_display_is_no_peer(
    conf: dict[str, Any], samsung_display: FakeSamsung
) -> None:
    samsung_display.replies[0x11] = None
    conf['samsung_display_target'] = samsung_display.target
    with mock.patch('anthias_server.lib.vendor_display.TIMEOUT_MS', 200):
        assert samsung.power_status() is PowerStatus.NO_PEER
        assert not samsung.probe()
        # A command that got no answer is still a failure.
        with pytest.raises(samsung_native.SamsungTimeoutError):
            samsung.set_power(True)


# ---------------------------------------------------------------------------
# A fake LG display on a pseudo-terminal
# ---------------------------------------------------------------------------


class FakeLg:
    """Answers LG two-letter requests on the master side of a pty.

    ``replies`` maps the request (``b'ka 01 FF'``) to the frame to send
    back, or ``None`` to stay silent.
    """

    def __init__(self, replies: dict[bytes, bytes | None]) -> None:
        self.replies = replies
        #: Seconds before each byte of a reply.
        self.gap = 0.0
        self.requests: list[bytes] = []
        self.master, slave = pty.openpty()
        tty.setraw(slave)
        self.path = os.ttyname(slave)
        # Keep the slave open so the pty survives between opens.
        self.slave = slave
        self._stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        buf = b''
        while not self._stop.is_set():
            try:
                chunk = os.read(self.master, 256)
            except OSError:
                return
            buf += chunk
            while b'\r' in buf:
                request, buf = buf.split(b'\r', 1)
                self.requests.append(request)
                reply = self.replies.get(request, b'a 01 NG00x')
                if reply is None:
                    continue
                if not self.gap:
                    os.write(self.master, reply)
                    continue
                for byte in reply:
                    if self._stop.wait(self.gap):
                        return
                    os.write(self.master, bytes([byte]))

    def close(self) -> None:
        self._stop.set()
        os.close(self.master)
        os.close(self.slave)


@pytest.fixture
def lg_display() -> Iterator[FakeLg]:
    display = FakeLg(
        {
            b'ka 01 FF': b'a 01 OK01x',
            b'ka 01 00': b'a 01 OK00x',
            b'ka 01 01': b'a 01 OK01x',
            b'xb 01 FF': b'b 01 OK90x',
            b'fy 01 FF': b'y 01 OK310KCZN12345x',
        }
    )
    yield display
    display.close()


def test_lg_native_power_round_trip(lg_display: FakeLg) -> None:
    assert lg_native.display_power_status(lg_display.path) == 'on'
    assert lg_native.display_set_power(lg_display.path, False) == (1, 1)
    assert lg_display.requests[-1] == b'ka 01 00'


def test_lg_native_ng_is_not_supported_with_its_code(
    lg_display: FakeLg,
) -> None:
    lg_display.replies[b'ka 01 FF'] = b'a 01 NG03x'
    with pytest.raises(lg_native.LgNotSupportedError) as info:
        lg_native.display_power_status(lg_display.path)
    assert info.value.code == 0x03
    assert info.value.command == 'ka'


def test_lg_native_silent_display_is_a_timeout(lg_display: FakeLg) -> None:
    lg_display.replies[b'ka 01 FF'] = None
    with pytest.raises(lg_native.LgTimeoutError):
        lg_native.display_power_status(lg_display.path, timeout_ms=200)


def test_lg_native_timeout_covers_the_whole_reply(
    lg_display: FakeLg,
) -> None:
    """Bytes trickling in, each within the timeout, do not extend it."""
    lg_display.gap = 0.2
    started = time.monotonic()
    with pytest.raises(lg_native.LgTimeoutError):
        lg_native.display_power_status(lg_display.path, timeout_ms=500)
    # The whole reply takes 2 s.
    assert time.monotonic() - started < 1.5


def test_lg_silent_display_is_no_peer(
    conf: dict[str, Any], lg_display: FakeLg
) -> None:
    lg_display.replies[b'ka 01 FF'] = None
    lg_display.replies[b'ka 01 01'] = None
    conf['lg_display_target'] = lg_display.path
    with (
        mock.patch('anthias_server.lib.vendor_display.TIMEOUT_MS', 200),
        mock.patch.object(display_telemetry, 'report') as report,
    ):
        assert lg.power_status() is PowerStatus.NO_PEER
        assert not lg.probe()
        with pytest.raises(lg_native.LgTimeoutError):
            lg.set_power(True)
    # Still recorded, so an unresponsive display shows up in telemetry.
    assert [call.kwargs for call in report.call_args_list] == [
        {'operation': 'power_status', 'backend': 'lg'},
        {'operation': 'probe', 'backend': 'lg'},
    ]
    assert all(
        isinstance(call.args[0], lg_native.LgTimeoutError)
        for call in report.call_args_list
    )


def test_viewer_replies_no_peer_for_a_silent_display(
    conf: dict[str, Any], lg_display: FakeLg
) -> None:
    import anthias_viewer as viewer

    lg_display.replies[b'ka 01 FF'] = None
    conf['lg_display_target'] = lg_display.path
    with (
        mock.patch('anthias_server.lib.vendor_display.TIMEOUT_MS', 200),
        mock.patch.object(
            display_backend, 'active', return_value=display_backend.LgBackend()
        ),
        mock.patch.object(viewer, 'reply_sender') as reply_sender,
    ):
        viewer._reply_cec_status('corr')
    reply_sender.send.assert_called_once_with(
        'corr',
        {
            'status': 'no-peer',
            'backend': 'lg',
            'error': 'no-reply',
            'target': lg_display.path,
        },
    )


def test_lg_native_refuses_network_targets() -> None:
    with pytest.raises(ValueError, match='serial'):
        lg_native.display_power_status('tcp://192.0.2.10')


def test_lg_native_validates_the_set_id() -> None:
    with pytest.raises(ValueError):
        lg_native.display_power_status('/dev/null', set_id=0)


def test_lg_wrapper_uses_the_configured_target(
    conf: dict[str, Any], lg_display: FakeLg
) -> None:
    conf['lg_display_target'] = lg_display.path
    assert lg.power_status() is PowerStatus.ON
    assert lg.set_power(True) == (1, 1)
    report = lg.diagnostics()
    assert report['power'] == 'on'
    assert report['input'] == 0x90
    assert report['serial_number'] == '310KCZN12345'
    # The rest are NG on this display, and recorded rather than fatal.
    assert set(report['errors']) >= {'software_version', 'temperature_code'}


def test_lg_network_target_is_a_configuration_error(
    conf: dict[str, Any],
) -> None:
    conf['lg_display_target'] = 'tcp://192.0.2.10'
    with pytest.raises(lg.LgConfigurationError):
        lg.power_status()


@pytest.mark.parametrize('value', ['0', '100', 'all'])
def test_lg_rejects_an_invalid_set_id(
    conf: dict[str, Any], value: str
) -> None:
    conf['lg_display_target'] = '/dev/ttyUSB0'
    conf['lg_set_id'] = value
    with pytest.raises(lg.LgConfigurationError):
        lg.power_status()


def test_lg_wire_lock_reports_busy(conf: dict[str, Any]) -> None:
    conf['lg_display_target'] = '/dev/ttyUSB0'
    with (
        mock.patch('anthias_server.lib.vendor_display._LOCK_WAIT_S', 0.01),
        lg.display._exclusive(),
        pytest.raises(lg.LgBusyError),
    ):
        lg.power_status()


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------


@pytest.fixture
def no_nec() -> Iterator[mock.MagicMock]:
    with (
        mock.patch.object(necpd, 'detect', return_value={}),
        mock.patch.object(necpd, 'probe', return_value=False) as probe,
    ):
        yield probe


@pytest.mark.parametrize(
    ('mode', 'expected'), [('samsung', 'samsung'), ('lg', 'lg')]
)
def test_forced_vendor_modes(
    conf: dict[str, Any], no_nec: mock.MagicMock, mode: str, expected: str
) -> None:
    conf['display_control'] = mode
    with (
        mock.patch.object(samsung, 'probe') as samsung_probe,
        mock.patch.object(lg, 'probe') as lg_probe,
    ):
        assert display_backend.select().name == expected
    samsung_probe.assert_not_called()
    lg_probe.assert_not_called()


def test_auto_never_probes_unconfigured_vendor_targets(
    conf: dict[str, Any], no_nec: mock.MagicMock
) -> None:
    with (
        mock.patch.object(samsung, 'probe') as samsung_probe,
        mock.patch.object(lg, 'probe') as lg_probe,
    ):
        assert display_backend.select().name == 'cec'
    samsung_probe.assert_not_called()
    lg_probe.assert_not_called()


@pytest.mark.parametrize(
    ('samsung_answers', 'lg_answers', 'expected'),
    [
        (True, True, 'samsung'),
        (False, True, 'lg'),
        (False, False, 'cec'),
    ],
)
def test_auto_picks_a_vendor_display_that_answers(
    conf: dict[str, Any],
    no_nec: mock.MagicMock,
    samsung_answers: bool,
    lg_answers: bool,
    expected: str,
) -> None:
    conf['samsung_display_target'] = 'tcp://192.0.2.10'
    conf['lg_display_target'] = '/dev/ttyUSB0'
    with (
        mock.patch.object(samsung, 'probe', return_value=samsung_answers),
        mock.patch.object(lg, 'probe', return_value=lg_answers),
    ):
        assert display_backend.select().name == expected


def test_auto_prefers_a_sharp_nec_display(conf: dict[str, Any]) -> None:
    conf['nec_display_target'] = 'tcp://192.0.2.20'
    conf['samsung_display_target'] = 'tcp://192.0.2.10'
    with (
        mock.patch.object(necpd, 'detect', return_value={}),
        mock.patch.object(necpd, 'probe', return_value=True),
        mock.patch.object(samsung, 'probe') as samsung_probe,
    ):
        assert display_backend.select().name == 'nec'
    samsung_probe.assert_not_called()


def test_selection_summary_redacts_the_vendor_target(
    conf: dict[str, Any],
) -> None:
    conf['display_control'] = 'samsung'
    conf['samsung_display_target'] = 'tcp://1234@192.0.2.10'
    with mock.patch.object(
        necpd, 'detect', return_value={'compute_module': None}
    ):
        display_backend.select()
    with mock.patch.object(display_telemetry, 'record_selection'):
        summary = display_backend.log_selection('samsung', 0)
    assert summary['detection'] == 'forced'
    assert summary['vendor_target'] == 'tcp://<redacted>:1515'


@pytest.mark.parametrize(
    'backend', [display_backend.SamsungBackend(), display_backend.LgBackend()]
)
def test_vendor_backends_refuse_remote_keys_and_input(
    backend: display_backend.DisplayBackend,
) -> None:
    with pytest.raises(display_backend.UnsupportedOperationError):
        backend.press_key(RemoteKey.VOLUME_UP)
    with pytest.raises(display_backend.UnsupportedOperationError):
        backend.switch_input()


@pytest.mark.django_db
@pytest.mark.parametrize('backend', ['samsung', 'lg'])
@pytest.mark.parametrize(
    ('route', 'kwargs'),
    [
        ('display_input', {}),
        ('display_volume', {'action': 'up'}),
        ('display_channel', {'action': 'up'}),
    ],
)
def test_remote_keys_and_input_are_refused_before_the_viewer(
    client: Client, backend: str, route: str, kwargs: dict[str, str]
) -> None:
    with (
        mock.patch.object(cec_client, 'available', return_value=True),
        mock.patch.object(cec_client, 'backend', return_value=backend),
        mock.patch.object(cec_client, '_ask') as ask,
    ):
        response = client.post(reverse(f'api:{route}_v2', kwargs=kwargs))
        page = client.post(
            reverse(f'anthias_app:settings_{route}', kwargs=kwargs)
        )
    assert response.status_code == 409
    assert 'Samsung or LG' in response.json()['message']
    assert page.status_code == 302
    expected = (
        diagnostics.NO_VOLUME_KEYS_MESSAGE
        if route == 'display_volume'
        else diagnostics.NO_REMOTE_KEYS_MESSAGE
    )
    assert response.json()['message'] == expected
    assert [str(m) for m in get_messages(page.wsgi_request)] == [expected]
    ask.assert_not_called()


def test_vendor_backends_share_the_interface() -> None:
    for backend, busy in (
        (display_backend.SamsungBackend(), samsung.SamsungBusyError),
        (display_backend.LgBackend(), lg.LgBusyError),
    ):
        assert backend.busy_errors() == (busy,)
        assert set(backend.busy_errors()) <= set(backend.errors())
        assert backend.preempted_errors() == ()


@pytest.mark.parametrize('backend', ['samsung', 'lg'])
def test_vendor_backend_routes_to_its_module(backend: str) -> None:
    module = samsung if backend == 'samsung' else lg
    instance = (
        display_backend.SamsungBackend()
        if backend == 'samsung'
        else display_backend.LgBackend()
    )
    with (
        mock.patch.object(
            module, 'power_status', return_value=PowerStatus.STANDBY
        ),
        mock.patch.object(module, 'set_power', return_value=(1, 1)),
        mock.patch.object(module, 'diagnostics', return_value={'x': 1}),
    ):
        assert instance.power_status() is PowerStatus.STANDBY
        assert instance.set_power(True) == (1, 1)
        assert instance.diagnostics() == {'x': 1}


# ---------------------------------------------------------------------------
# Server side
# ---------------------------------------------------------------------------


class _Redis:
    def __init__(self, values: dict[str, bytes]) -> None:
        self.values = values

    def get(self, key: str) -> bytes | None:
        return self.values.get(key)


@pytest.mark.parametrize('backend', [b'samsung', b'lg'])
def test_available_counts_a_vendor_display(backend: bytes) -> None:
    with mock.patch(
        'anthias_server.lib.cec_client.connect_to_redis',
        return_value=_Redis({cec_client.BACKEND_KEY: backend}),
    ):
        assert cec_client.available() is True


def test_a_busy_reply_does_not_blame_cec() -> None:
    """The same reply comes from every backend."""
    with pytest.raises(
        cec_client.ViewerUnavailableError, match='display control was busy'
    ) as info:
        cec_client._command_result({'busy': True})
    assert 'CEC' not in str(info.value)


def test_reply_budget_covers_the_vendor_worst_cases() -> None:
    assert cec_client.REPLY_TIMEOUT_MS > samsung.MAX_OPERATION_S * 1000
    assert cec_client.REPLY_TIMEOUT_MS > lg.MAX_OPERATION_S * 1000


@pytest.mark.parametrize(
    ('backend', 'status', 'expected'),
    [
        ('samsung', PowerStatus.ON, True),
        ('samsung', PowerStatus.ERROR, 'Samsung error'),
        ('samsung', PowerStatus.NO_PEER, 'No Samsung display detected'),
        ('lg', PowerStatus.STANDBY, False),
        ('lg', PowerStatus.ERROR, 'LG error'),
        ('lg', PowerStatus.NO_PEER, 'No LG display detected'),
    ],
)
def test_display_power_strings_name_the_vendor(
    backend: str, status: PowerStatus, expected: str | bool
) -> None:
    with (
        mock.patch.object(cec_client, 'backend', return_value=backend),
        mock.patch.object(
            cec_client, 'power_reading', return_value=(status, {})
        ),
    ):
        assert diagnostics.get_display_power() == expected


@pytest.mark.parametrize('mode', ['samsung', 'lg'])
def test_no_display_control_message_points_at_the_settings_page(
    conf: dict[str, Any], mode: str
) -> None:
    conf['display_control'] = mode
    message = diagnostics.no_display_control_message()
    assert 'Display control in Settings' in message


def test_vendor_backends_have_no_health_report() -> None:
    with (
        mock.patch.object(
            diagnostics, 'display_control_backend', return_value='samsung'
        ),
        mock.patch('anthias_server.lib.diagnostics.utils.connect_to_redis'),
    ):
        assert diagnostics.refresh_display_diagnostics() is None
        assert diagnostics.get_display_diagnostics() == {
            'backend': 'samsung',
            'data': None,
        }


def test_api_schema_lists_the_backends_as_an_open_set() -> None:
    out = io.StringIO()
    call_command('spectacular', format='openapi-json', stdout=out)
    schema = json.loads(out.getvalue())
    operation = schema['paths']['/api/v2/display-diagnostics']['get']
    content = operation['responses']['200']['content']['application/json']
    backend = content['schema']['properties']['backend']
    assert backend['enum'] == ['cec', 'nec', 'samsung', 'lg', 'none']
    assert 'must accept values they do not know' in backend['description']


# ---------------------------------------------------------------------------
# Telemetry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('target', 'default_port', 'expected'),
    [
        ('/dev/ttyUSB0', '1515', '/dev/ttyUSB0'),
        ('tcp://192.0.2.10', '1515', 'tcp://<redacted>:1515'),
        ('tcp://0000@192.0.2.10:1600', '1515', 'tcp://<redacted>:1600'),
        ('tcp://192.0.2.10', '7142', 'tcp://<redacted>:7142'),
    ],
)
def test_redact_target_drops_hosts_and_pins(
    target: str, default_port: str, expected: str
) -> None:
    assert (
        display_telemetry.redact_target(target, default_port=default_port)
        == expected
    )


def test_native_vendor_errors_are_categorized() -> None:
    from anthias_common import display_stats

    for exc, category in (
        (
            samsung_native.SamsungNotSupportedError('nak'),
            display_stats.ERR_UNSUPPORTED,
        ),
        (lg_native.LgProtocolError('bad'), display_stats.ERR_PROTOCOL),
        (lg_native.LgPanicError('bug'), display_stats.ERR_PROTOCOL),
        (
            samsung_native.SamsungTransportError('io'),
            display_stats.ERR_TRANSPORT,
        ),
        (lg_native.LgTimeoutError('quiet'), display_stats.ERR_TRANSPORT),
        (samsung.SamsungBusyError('busy'), display_stats.ERR_BUSY),
    ):
        assert display_telemetry.error_category(exc) == category


def test_expected_vendor_states_are_not_events() -> None:
    for exc in (
        samsung_native.SamsungTimeoutError('quiet'),
        lg_native.LgNotSupportedError('ng'),
        samsung.SamsungNotConfiguredError('none'),
        lg.LgConfigurationError('bad id'),
        lg.LgBusyError('busy'),
    ):
        assert display_telemetry.is_expected(exc)
    for exc in (
        samsung_native.SamsungProtocolError('garbled'),
        lg_native.LgTransportError('unplugged'),
    ):
        assert not display_telemetry.is_expected(exc)


def test_selection_info_reports_vendor_backends() -> None:
    info = display_telemetry._selection_info(
        {'backend': 'lg', 'mode': 'lg', 'compute_module': ''}
    )
    assert info['display_backend'] == 'lg'
    assert info['display_mode'] == 'forced'


def test_samsung_events_carry_the_crate_version() -> None:
    tags = display_telemetry.context('set_power', backend='samsung')
    assert tags['samsung_rs_version'] == samsung_native.SAMSUNG_RS_VERSION
