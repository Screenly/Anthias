"""Sharp/NEC display control: the Rust module, its Python wrapper, and
how the viewer and server use it as a display-control backend.

The end-to-end tests drive the real ``anthias_native.necpd`` extension
against a fake display speaking NEC's external control protocol over
TCP — the same protocol the Compute Module's UART carries — so the
framing, check character and reply parsing are exercised from Python
exactly as on a device, minus the hardware.
"""

import json
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest

from anthias_server.lib import (
    cec,
    cec_client,
    diagnostics,
    display_backend,
    necpd,
)
from anthias_server.lib.cec import PowerStatus

native = pytest.importorskip('anthias_native.necpd')


@pytest.fixture(autouse=True)
def _restore_active_backend() -> Iterator[None]:
    """Selection replaces the module-level backend; put it back."""
    with mock.patch.object(
        display_backend, '_active', display_backend._active
    ):
        yield


# ---------------------------------------------------------------------------
# A fake Sharp/NEC display on the LAN control port
# ---------------------------------------------------------------------------


def _bcc(data: bytes) -> int:
    out = 0
    for b in data:
        out ^= b
    return out


def _reply_frame(kind: bytes, payload: bytes) -> bytes:
    body = b'0' + b'0' + b'A' + kind + f'{len(payload) + 2:02X}'.encode()
    body += b'\x02' + payload + b'\x03'
    return b'\x01' + body + bytes([_bcc(body)]) + b'\r'


class FakeDisplay:
    """Answers requests from a table of ``(type, payload) -> reply``.

    Unknown commands get the NULL message and unknown opcodes an
    "unsupported" result, as a real display answers.
    """

    def __init__(
        self,
        replies: dict[tuple[bytes, bytes], tuple[bytes, bytes]],
        delay: float = 0.0,
    ):
        self.replies = replies
        self.delay = delay
        self.requests: list[tuple[bytes, bytes]] = []
        self.connections = 0
        self.first_request = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @property
    def target(self) -> str:
        return f'tcp://127.0.0.1:{self.port}'

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            with conn:
                self._handle(conn)

    def _handle(self, conn: socket.socket) -> None:
        buf = b''
        while True:
            try:
                chunk = conn.recv(256)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b'\r' in buf:
                frame, buf = buf.split(b'\r', 1)
                kind = frame[4:5]
                payload = frame[8:-2]
                self.requests.append((kind, payload))
                self.first_request.set()
                if self.delay:
                    time.sleep(self.delay)
                reply = self.replies.get((kind, payload))
                if reply is None and kind == b'C':
                    # An opcode the model lacks: result 01, as displays
                    # answer.
                    reply = (b'D', b'01' + payload + b'00' + b'0' * 8)
                if reply is None:
                    reply = (b'B', b'BE')
                conn.sendall(_reply_frame(*reply))

    def close(self) -> None:
        self.sock.close()


Exchange = tuple[tuple[bytes, bytes], tuple[bytes, bytes]]


def _get(
    opcode: int, current: int, maximum: int = 0xFF, result: int = 0
) -> Exchange:
    return (
        (b'C', f'{opcode:04X}'.encode()),
        (
            b'D',
            f'{result:02X}{opcode:04X}00{maximum:04X}{current:04X}'.encode(),
        ),
    )


def _set(opcode: int, value: int, maximum: int = 0xFF) -> Exchange:
    return (
        (b'E', f'{opcode:04X}{value:04X}'.encode()),
        (b'F', f'00{opcode:04X}00{maximum:04X}{value:04X}'.encode()),
    )


def _hex(text: str) -> bytes:
    return text.encode().hex().upper().encode()


HEALTHY = dict(
    [
        ((b'A', b'01D6'), (b'B', b'0200D60000040001')),
        ((b'A', b'C203D60001'), (b'B', b'00C203D60001')),
        ((b'A', b'C203D60004'), (b'B', b'00C203D60004')),
        ((b'A', b'C217'), (b'B', b'C317' + _hex('MA551') + b'00')),
        ((b'A', b'C216'), (b'B', b'C316' + _hex('1Y012345') + b'00')),
        ((b'A', b'CA0200'), (b'B', b'CB020000R2.000\x00')),
        ((b'A', b'CA0201'), (b'B', b'CB020001R1.000\x00')),
        ((b'A', b'CA0202'), (b'B', b'CB020002R0.100\x00')),
        ((b'A', b'CA0203'), (b'B', b'CB020003R0.010\x00')),
        ((b'A', b'B1'), (b'B', b'A100')),
        ((b'A', b'07'), (b'B', b'4E0018A41770')),
        ((b'A', b'C211'), (b'B', b'C3111A0C11030C0000')),
        ((b'A', b'C22A02'), (b'B', b'C32A0002040011223344AA')),
        ((b'A', b'C22A45'), (b'B', b'C32A004504C000020A')),
        _get(0x0278, 1, maximum=2),
        _set(0x0278, 1, maximum=2),
        _set(0x0278, 2, maximum=2),
        _get(0x0279, 70),
        _get(0x027A, 1, maximum=1),
        _set(0x027A, 1, maximum=1),
        _get(0x027B, 1),
        _get(0x0060, 136),
    ]
)


@pytest.fixture
def display() -> Iterator[FakeDisplay]:
    fake = FakeDisplay(HEALTHY)
    yield fake
    fake.close()


# ---------------------------------------------------------------------------
# The extension, end to end
# ---------------------------------------------------------------------------


def test_native_reads_and_sets_power(display: FakeDisplay) -> None:
    assert native.power_status(display.target) == 'on'
    assert native.set_power(display.target, False) == 'off'
    assert native.set_power(display.target, True) == 'on'
    # Monitor ID 1 is the default destination.
    assert (b'A', b'C203D60004') in display.requests


def test_native_get_and_set_parameter(display: FakeDisplay) -> None:
    v = native.get_parameter(display.target, 0x0060)
    assert v['current_value'] == 136
    assert v['result'] == 0
    assert (
        native.set_parameter(display.target, 0x0278, 2)['current_value'] == 2
    )


def test_native_snapshot_reports_unsupported_health_readings() -> None:
    replies = HEALTHY | dict(
        [_get(0x0279, 0, result=1), _get(0x027B, 0, result=1)]
    )
    fake = FakeDisplay(replies)
    try:
        report = native.diagnostics(fake.target)
    finally:
        fake.close()
    for field in (
        'temperatures',
        'fans',
        'power_on_hours',
        'total_operating_hours',
    ):
        assert report[field] == {
            'error': 'command not supported by this display'
        }


def test_native_diagnostics_reports_what_the_display_supports(
    display: FakeDisplay,
) -> None:
    report = native.diagnostics(display.target)
    assert report['power'] == 'on'
    assert report['model'] == 'MA551'
    assert report['serial_number'] == '1Y012345'
    assert report['self_diagnosis'] == [
        {'code': 0, 'text': 'Normal', 'ok': True}
    ]
    assert report['temperatures'] == [
        {'sensor': 1, 'celsius': 35.0},
        {'sensor': 2, 'celsius': 35.0},
    ]
    assert report['fans'] == [{'fan': 1, 'status': 'On', 'ok': True}]
    assert report['settings']['input'] == {
        'value': 136,
        'max': 255,
        'text': 'Compute Module',
    }
    assert report['firmware'] == ['R2.000', 'R1.000', 'R0.100', 'R0.010']
    assert report['clock'] == '2026-12-17 12:00'
    assert report['lan_mac'] == '00-11-22-33-44-aa'
    assert report['lan_ip'] == '192.0.2.10'
    assert 'H Frequency: 63.08 kHz' in report['timing']
    # Opcodes the model lacks are reported, not fatal.
    assert 'error' in report['settings']['brightness']
    assert 'incomplete' not in report
    json.dumps(report)


def test_native_timeout_when_nothing_answers() -> None:
    silent = socket.socket()
    silent.bind(('127.0.0.1', 0))
    silent.listen()
    port = silent.getsockname()[1]
    try:
        with pytest.raises(native.NecTimeoutError):
            native.power_status(f'tcp://127.0.0.1:{port}', timeout_ms=100)
    finally:
        silent.close()


def test_native_unsupported_opcode(display: FakeDisplay) -> None:
    assert native.get_parameter(display.target, 0x1234)['result'] == 1
    # A command the display answers with the NULL message twice (once
    # more on the SDK-style retry) is not supported.
    with pytest.raises(native.NecNotSupportedError):
        native.set_parameter(display.target, 0x1234, 1)


def test_native_cancelled_diagnostics_sends_nothing(
    display: FakeDisplay,
) -> None:
    token = native.CancelToken()
    assert token.cancelled is False
    token.cancel()
    assert token.cancelled is True
    with pytest.raises(native.NecCancelledError):
        native.diagnostics(display.target, cancel=token)
    assert display.requests == []


def test_native_diagnostics_with_an_unraised_token(
    display: FakeDisplay,
) -> None:
    report = native.diagnostics(display.target, cancel=native.CancelToken())
    assert report['model'] == 'MA551'


def test_native_validates_monitor_id_before_opening_transport() -> None:
    with pytest.raises(ValueError, match='monitor ID'):
        native.power_status('/dev/does-not-exist-necpd', monitor_id='101')


def test_native_unreachable_target_is_a_nec_error() -> None:
    with pytest.raises(native.NecError):
        native.power_status('/dev/does-not-exist-necpd')


# ---------------------------------------------------------------------------
# lib.necpd
# ---------------------------------------------------------------------------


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


def test_necpd_uses_the_configured_target(
    conf: dict[str, Any], display: FakeDisplay
) -> None:
    conf['nec_display_target'] = display.target
    assert necpd.power_status() is PowerStatus.ON
    assert necpd.set_power(False) == (1, 1)
    report = necpd.diagnostics()
    assert report['model'] == 'MA551'
    assert 'detection' in report


def test_necpd_without_a_target_is_unavailable(conf: dict[str, Any]) -> None:
    with mock.patch.object(necpd, 'detect', return_value={}):
        assert necpd.target() is None
        with pytest.raises(necpd.NecUnavailableError):
            necpd.power_status()
        assert necpd.probe() is False


def test_necpd_falls_back_to_the_detected_uart(conf: dict[str, Any]) -> None:
    with mock.patch.object(
        necpd,
        'detect',
        return_value={'serial_port': '/dev/ttyS0', 'compute_module': 'CM4'},
    ):
        assert necpd.target() == '/dev/ttyS0'


def test_forced_nec_does_not_infer_a_non_compute_module_uart(
    conf: dict[str, Any],
) -> None:
    conf['display_control'] = 'nec'
    with (
        mock.patch.object(
            necpd,
            'detect',
            return_value={'compute_module': None, 'serial_port': '/dev/ttyS0'},
        ),
        mock.patch.object(native, 'display_power_status') as query,
    ):
        backend = display_backend.select()
        with pytest.raises(necpd.NecUnavailableError):
            backend.power_status()
    query.assert_not_called()


def test_viewer_replies_to_an_invalid_monitor_id(conf: dict[str, Any]) -> None:
    import anthias_viewer as viewer

    conf['nec_display_target'] = '/dev/does-not-exist-necpd'
    conf['nec_monitor_id'] = '101'
    with (
        mock.patch.object(
            display_backend,
            'active',
            return_value=display_backend.NecBackend(),
        ),
        mock.patch.object(viewer.reply_sender, 'send') as send,
    ):
        viewer._reply_cec_status('status')
        viewer._reply_cec_set_power('power', on=True)
    status_reply, power_reply = send.call_args_list
    assert status_reply.args[0] == 'status'
    assert status_reply.args[1]['status'] == 'error'
    assert status_reply.args[1]['error'] == 'settings-invalid'
    assert power_reply.args[0] == 'power'
    assert power_reply.args[1]['error'] == 'settings-invalid'


def test_necpd_refuses_to_share_the_wire(conf: dict[str, Any]) -> None:
    conf['nec_display_target'] = '/dev/ttyS0'
    with (
        mock.patch.object(necpd, '_LOCK_WAIT_S', 0.01),
        necpd._exclusive(),
        pytest.raises(necpd.NecBusyError),
    ):
        necpd.power_status()


def test_power_requests_preempt_a_running_snapshot(
    conf: dict[str, Any],
) -> None:
    """A power request cancels the snapshot holding the wire and gets it
    within about one command round-trip, instead of waiting out the
    whole snapshot (or giving up as busy after ``_LOCK_WAIT_S``)."""
    delay = 0.2
    fake = FakeDisplay(HEALTHY, delay=delay)
    conf['nec_display_target'] = fake.target
    outcome: dict[str, Any] = {}

    def snapshot() -> None:
        try:
            outcome['report'] = necpd.diagnostics()
        except Exception as exc:
            outcome['error'] = exc

    worker = threading.Thread(target=snapshot)
    try:
        with mock.patch.object(necpd, 'detect', return_value={}):
            worker.start()
            assert fake.first_request.wait(5)
            started = time.monotonic()
            assert necpd.set_power(False) == (1, 1)
            took = time.monotonic() - started
            worker.join(5)
    finally:
        fake.close()
    assert not worker.is_alive()
    assert isinstance(outcome.get('error'), necpd.NecPreemptedError)
    # The snapshot alone is 20-odd commands, several seconds at this
    # delay; the power request waited for one in flight, plus its own.
    assert took < 4 * delay + 1
    assert (b'A', b'C203D60004') in fake.requests
    assert necpd._snapshot_cancels == set()


@pytest.mark.parametrize('snapshots', [1, 2])
def test_a_power_request_cancels_every_snapshot_waiting_for_the_wire(
    conf: dict[str, Any], display: FakeDisplay, snapshots: int
) -> None:
    """Overlapping snapshots each register a token; preempting cancels
    all of them, not just the newest."""
    conf['nec_display_target'] = display.target
    errors: list[BaseException] = []

    def snapshot() -> None:
        try:
            necpd.diagnostics()
        except Exception as exc:
            errors.append(exc)

    workers = [threading.Thread(target=snapshot) for _ in range(snapshots)]
    with necpd._exclusive():
        for worker in workers:
            worker.start()
        deadline = time.monotonic() + 5
        while len(necpd._snapshot_cancels) < snapshots:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        necpd._preempt_diagnostics()
    for worker in workers:
        worker.join(5)
    assert len(errors) == snapshots
    assert all(isinstance(e, necpd.NecPreemptedError) for e in errors)
    assert display.requests == []
    assert necpd._snapshot_cancels == set()


def test_preempting_without_a_snapshot_is_a_no_op() -> None:
    assert necpd._snapshot_cancels == set()
    necpd._preempt_diagnostics()


def test_errors_never_import_the_extension() -> None:
    """An extension whose shared library fails to load (``OSError``)
    must not escape from the ``except necpd.errors()`` clause."""
    broken = OSError('cannot open shared object file')
    with (
        mock.patch.object(necpd, '_native', side_effect=broken),
        mock.patch.dict('sys.modules', {'anthias_native.necpd': None}),
    ):
        caught = necpd.errors()
        assert OSError in caught
        assert ImportError in caught
        assert native.NecError not in caught
        try:
            necpd.power_status()
        except necpd.errors() as exc:
            handled: BaseException = exc
        assert handled is broken
    assert native.NecError in necpd.errors()


# ---------------------------------------------------------------------------
# Volume and mute, end to end
# ---------------------------------------------------------------------------


def _volume_display(
    level: int, muted: bool, maximum: int = 100
) -> FakeDisplay:
    mute = 1 if muted else 2
    return FakeDisplay(
        dict(
            [
                _get(necpd.VOLUME_OPCODE, level, maximum=maximum),
                *(
                    _set(necpd.VOLUME_OPCODE, v, maximum=maximum)
                    for v in (level - 1, level + 1)
                    if v >= 0
                ),
                _get(necpd.MUTE_OPCODE, mute, maximum=2),
                _set(necpd.MUTE_OPCODE, 1, maximum=2),
                _set(necpd.MUTE_OPCODE, 2, maximum=2),
            ]
        )
    )


def _writes(display: FakeDisplay) -> list[bytes]:
    return [payload for kind, payload in display.requests if kind == b'E']


@pytest.mark.parametrize(
    ('level', 'maximum', 'up', 'written'),
    [
        (40, 100, True, 41),
        (40, 100, False, 39),
        # At either end of the range: nothing to write.
        (100, 100, True, None),
        (0, 100, False, None),
        # Above the reported maximum: "up" must not pull it down to
        # the maximum, and "down" still steps by one.
        (120, 100, True, None),
        (120, 100, False, 119),
    ],
)
def test_step_volume_writes_one_step_within_range(
    conf: dict[str, Any],
    level: int,
    maximum: int,
    up: bool,
    written: int | None,
) -> None:
    display = _volume_display(level, muted=False, maximum=maximum)
    conf['nec_display_target'] = display.target
    try:
        assert necpd.step_volume(up=up) == (1, 1)
    finally:
        display.close()
    expected = [] if written is None else [f'0062{written:04X}'.encode()]
    assert _writes(display) == expected


@pytest.mark.parametrize(('muted', 'written'), [(False, 1), (True, 2)])
def test_toggle_mute_flips_the_display_mute(
    conf: dict[str, Any], muted: bool, written: int
) -> None:
    display = _volume_display(40, muted=muted)
    conf['nec_display_target'] = display.target
    try:
        assert necpd.toggle_mute() == (1, 1)
    finally:
        display.close()
    assert _writes(display) == [f'008D{written:04X}'.encode()]


@pytest.mark.parametrize(
    'press',
    [lambda: necpd.step_volume(up=True), necpd.toggle_mute],
    ids=['volume', 'mute'],
)
def test_read_and_write_share_one_connection(
    conf: dict[str, Any], press: Any
) -> None:
    """The step is read and written over one open connection, not a
    reopen per command, so nothing of ours can land in between."""
    display = _volume_display(40, muted=False)
    conf['nec_display_target'] = display.target
    try:
        press()
    finally:
        display.close()
    assert [kind for kind, _ in display.requests] == [b'C', b'E']
    assert display.connections == 1


@pytest.mark.parametrize(
    ('opcode', 'press'),
    [
        (necpd.VOLUME_OPCODE, lambda: necpd.step_volume(up=True)),
        (necpd.MUTE_OPCODE, necpd.toggle_mute),
    ],
    ids=['volume', 'mute'],
)
def test_volume_on_a_display_without_audio_is_unsupported(
    conf: dict[str, Any], opcode: int, press: Any
) -> None:
    # The display answers the read, explicitly, with result 01
    # ("unsupported"), so a silent display (a timeout) can't pass this.
    display = FakeDisplay(dict([_get(opcode, 0, maximum=0, result=1)]))
    conf['nec_display_target'] = display.target
    try:
        with pytest.raises(native.NecNotSupportedError) as raised:
            press()
    finally:
        display.close()
    assert not isinstance(raised.value, native.NecTimeoutError)
    assert raised.value.operation in ('step_volume', 'toggle_mute')
    assert display.requests == [(b'C', f'{opcode:04X}'.encode())]


def test_volume_preempts_a_running_snapshot(conf: dict[str, Any]) -> None:
    conf['nec_display_target'] = '/dev/ttyS0'
    with (
        mock.patch.object(necpd, '_preempt_diagnostics') as preempt,
        mock.patch.object(necpd, '_run', return_value=(1, 1)),
    ):
        necpd.step_volume(up=True)
        necpd.toggle_mute()
    assert preempt.call_count == 2


def test_viewer_presses_volume_keys_on_a_nec_display(
    conf: dict[str, Any],
) -> None:
    """The viewer's ``display_key_*`` handler with the NEC backend
    active answers like CEC's, so the server needs no NEC branch."""
    import anthias_viewer as viewer

    display = _volume_display(40, muted=False)
    conf['nec_display_target'] = display.target
    try:
        with (
            mock.patch.object(
                display_backend,
                'active',
                return_value=display_backend.NecBackend(),
            ),
            mock.patch.object(viewer, 'reply_sender') as sender,
        ):
            viewer._reply_display_key('corr', cec.RemoteKey.VOLUME_UP)
    finally:
        display.close()
    assert sender.send.call_args.args == (
        'corr',
        {'acknowledged': 1, 'attempted': 1},
    )


def test_necpd_passes_the_monitor_id(conf: dict[str, Any]) -> None:
    conf['nec_display_target'] = '/dev/ttyS0'
    conf['nec_monitor_id'] = ' 7 '
    with mock.patch.object(
        native, 'display_power_status', return_value='on'
    ) as ps:
        necpd.power_status()
    assert ps.call_args.kwargs['monitor_id'] == '7'


def test_necpd_cli(
    conf: dict[str, Any], display: FakeDisplay, capsys: Any
) -> None:
    conf['nec_display_target'] = display.target
    assert necpd.main(['status']) == 0
    assert json.loads(capsys.readouterr().out) == 'on'
    assert necpd.main(['bogus']) == 2


# ---------------------------------------------------------------------------
# lib.display_backend
# ---------------------------------------------------------------------------


CM4 = {
    'compute_module': 'CM4',
    'serial_port': '/dev/ttyS0',
    'warnings': ['console on the UART'],
}


@pytest.mark.parametrize(
    ('mode', 'detected', 'probe', 'expected'),
    [
        ('cec', CM4, True, 'cec'),
        ('nec', {}, False, 'nec'),
        ('auto', CM4, True, 'nec'),
        ('auto', CM4, False, 'cec'),
        # Not a Compute Module: the UART is never written to.
        (
            'auto',
            {'compute_module': None, 'serial_port': '/dev/ttyS0'},
            True,
            'cec',
        ),
        ('auto', {'compute_module': 'CM3', 'serial_port': None}, True, 'cec'),
        ('bogus', CM4, True, 'nec'),
    ],
)
def test_select(
    conf: dict[str, Any],
    mode: str,
    detected: dict[str, Any],
    probe: bool,
    expected: str,
) -> None:
    conf['display_control'] = mode
    with (
        mock.patch.object(necpd, 'detect', return_value=detected),
        mock.patch.object(necpd, 'probe', return_value=probe) as probed,
    ):
        assert display_backend.select().name == expected
        assert display_backend.active().name == expected
    if mode == 'auto' and not (
        detected.get('compute_module') and detected.get('serial_port')
    ):
        probed.assert_not_called()


def test_auto_probes_a_configured_target_on_any_board(
    conf: dict[str, Any],
) -> None:
    """A configured target is probed whatever the board: detection is
    read only for the selection summary, and a non-Compute Module board
    does not gate it."""
    conf['nec_display_target'] = 'tcp://192.0.2.10'
    with (
        mock.patch.object(
            necpd, 'detect', return_value={'compute_module': None}
        ),
        mock.patch.object(necpd, 'probe', return_value=True) as probed,
    ):
        assert display_backend.select().name == 'nec'
    probed.assert_called_once()


def test_auto_survives_a_detection_failure(conf: dict[str, Any]) -> None:
    with mock.patch.object(necpd, 'detect', side_effect=OSError('boom')):
        assert display_backend.select().name == 'cec'


def test_backends_share_one_interface() -> None:
    for backend in (
        display_backend.CecBackend(),
        display_backend.NecBackend(),
    ):
        assert backend.errors()
        assert backend.busy_errors()
        assert set(backend.preempted_errors()) <= set(backend.errors())
    assert display_backend.CecBackend().preempted_errors() == ()
    assert display_backend.NecBackend().preempted_errors() == (
        necpd.NecPreemptedError,
    )


def test_cec_backend_delegates() -> None:
    backend = display_backend.CecBackend()
    with (
        mock.patch.object(cec, 'power_status', return_value=PowerStatus.ON),
        mock.patch.object(cec, 'set_power', return_value=(2, 2)),
        mock.patch.object(cec.CecAdapter, 'enumerate', return_value=[]),
    ):
        assert backend.power_status() is PowerStatus.ON
        assert backend.set_power(True) == (2, 2)
        assert backend.diagnostics() == {'adapters': [], 'power': 'on'}


def test_publish_writes_the_backend() -> None:
    client = mock.MagicMock()
    with mock.patch(
        'anthias_common.utils.connect_to_redis', return_value=client
    ):
        display_backend.publish('nec')
    client.set.assert_called_once_with(display_backend.BACKEND_KEY, 'nec')


def test_backend_key_matches_the_server_copy() -> None:
    assert display_backend.BACKEND_KEY == cec_client.BACKEND_KEY


# ---------------------------------------------------------------------------
# Viewer handlers answer through the active backend
# ---------------------------------------------------------------------------


@pytest.fixture
def nec_active() -> Iterator[display_backend.NecBackend]:
    backend = display_backend.NecBackend()
    from anthias_server.settings import settings

    with (
        mock.patch.object(display_backend, '_active', backend),
        mock.patch.dict(settings.data, {'nec_display_target': '/dev/ttyAMA0'}),
    ):
        yield backend


def test_power_poll_during_slow_snapshot(
    nec_active: display_backend.NecBackend,
) -> None:
    """The five-minute poll arrives during a snapshot longer than the lock wait."""
    import anthias_viewer as viewer
    from anthias_server.settings import settings

    fake = FakeDisplay(HEALTHY, delay=0.02)
    try:
        with (
            mock.patch.dict(
                settings.data, {'nec_display_target': fake.target}
            ),
            mock.patch.object(necpd, '_LOCK_WAIT_S', 0.001),
            mock.patch.object(necpd, 'detect', return_value={}),
            mock.patch.object(viewer, 'reply_sender') as sender,
        ):
            viewer.commands['display_diagnostics']('snapshot')
            try:
                assert fake.first_request.wait(5)
                viewer.commands['display_power_status']('poll')
                sender.send.assert_called_once_with(
                    'poll', {'status': 'unknown', 'deferred': True}
                )
            finally:
                assert viewer._display_diagnostics_lock.acquire(timeout=5)
                viewer._display_diagnostics_lock.release()
            report = sender.send.call_args.args[1]['data']
            assert report['model'] == 'MA551'
            assert report['lan_ip'] == '192.0.2.10'
            viewer.commands['display_power_status']('retry')
            sender.send.assert_called_with('retry', {'status': 'on'})
    finally:
        fake.close()


def test_viewer_power_status_uses_the_backend(
    nec_active: display_backend.NecBackend,
) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(necpd, 'power_status', return_value=PowerStatus.ON),
    ):
        viewer._reply_cec_status('corr')
    sender.send.assert_called_once_with('corr', {'status': 'on'})


def test_viewer_power_status_error(
    nec_active: display_backend.NecBackend,
) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(
            necpd, 'power_status', side_effect=native.NecTimeoutError('x')
        ),
    ):
        viewer._reply_cec_status('corr')
    sender.send.assert_called_once_with(
        'corr',
        {
            'status': 'error',
            'backend': 'nec',
            'error': 'no-reply',
            'target': '/dev/ttyAMA0',
        },
    )


def test_viewer_power_status_reports_a_missing_extension(
    nec_active: display_backend.NecBackend,
) -> None:
    """A native wheel that fails to load is a handled error, so the
    server gets a reply instead of waiting out its timeout."""
    import anthias_viewer as viewer

    missing = ImportError('cannot load anthias_native')
    with (
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(necpd, '_native', side_effect=missing),
        mock.patch.object(necpd, 'power_status', side_effect=missing),
    ):
        assert ImportError in necpd.errors()
        viewer._reply_cec_status('corr')
    sender.send.assert_called_once_with(
        'corr',
        {
            'status': 'error',
            'backend': 'nec',
            'error': 'unknown',
            'target': '/dev/ttyAMA0',
        },
    )


@pytest.mark.parametrize(
    ('effect', 'payload'),
    [
        ((1, 1), {'acknowledged': 1, 'attempted': 1}),
        (
            necpd.NecBusyError('busy'),
            {'busy': True, 'acknowledged': 0, 'attempted': 0},
        ),
        (
            OSError('gone'),
            {
                'acknowledged': 0,
                'attempted': 0,
                'backend': 'nec',
                'error': 'unknown',
                'target': '/dev/ttyAMA0',
            },
        ),
    ],
)
def test_viewer_set_power_uses_the_backend(
    nec_active: display_backend.NecBackend,
    effect: Any,
    payload: dict[str, Any],
) -> None:
    import anthias_viewer as viewer

    kwargs = (
        {'side_effect': effect}
        if isinstance(effect, Exception)
        else {'return_value': effect}
    )
    with (
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(necpd, 'set_power', **kwargs),
    ):
        viewer._reply_cec_set_power('corr', False)
    sender.send.assert_called_once_with('corr', payload)


def test_viewer_diagnostics(nec_active: display_backend.NecBackend) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(necpd, 'diagnostics', return_value={'power': 'on'}),
    ):
        viewer._reply_display_diagnostics('corr')
        viewer._reply_display_diagnostics(None)
    sender.send.assert_called_once_with(
        'corr', {'backend': 'nec', 'data': {'power': 'on'}}
    )


def test_viewer_diagnostics_preempted(
    nec_active: display_backend.NecBackend,
) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(
            necpd,
            'diagnostics',
            side_effect=necpd.NecPreemptedError('power request'),
        ),
    ):
        viewer._reply_display_diagnostics('corr')
    sender.send.assert_called_once_with(
        'corr', {'backend': 'nec', 'preempted': True}
    )


def test_viewer_diagnostics_error(
    nec_active: display_backend.NecBackend,
) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(viewer, 'reply_sender') as sender,
        mock.patch.object(
            necpd, 'diagnostics', side_effect=necpd.NecUnavailableError('no')
        ),
    ):
        viewer._reply_display_diagnostics('corr')
    sender.send.assert_called_once_with(
        'corr',
        {
            'backend': 'nec',
            'error': 'not-configured',
            'target': '/dev/ttyAMA0',
        },
    )


def test_viewer_refuses_display_commands_while_selecting(
    nec_active: display_backend.NecBackend,
) -> None:
    import anthias_viewer as viewer

    viewer._display_backend_selecting.set()
    try:
        with (
            mock.patch.object(viewer, 'reply_sender') as sender,
            mock.patch.object(necpd, 'power_status') as status,
            mock.patch.object(necpd, 'set_power') as power,
            mock.patch.object(necpd, 'diagnostics') as snapshot,
        ):
            viewer._reply_cec_status('status')
            viewer._reply_cec_set_power('power', on=True)
            viewer._reply_display_diagnostics('diag')
    finally:
        viewer._display_backend_selecting.clear()
    status.assert_not_called()
    power.assert_not_called()
    snapshot.assert_not_called()
    starting = viewer._DISPLAY_CONTROL_STARTING
    assert sender.send.call_args_list == [
        mock.call('status', {'status': 'error', 'error': starting}),
        mock.call('power', {'busy': True, 'acknowledged': 0, 'attempted': 0}),
        mock.call('diag', {'backend': 'nec', 'error': starting}),
    ]


@pytest.mark.parametrize('fails', [False, True])
def test_viewer_selection_opens_display_commands(fails: bool) -> None:
    import anthias_viewer as viewer

    viewer._display_backend_selecting.set()
    with (
        mock.patch.object(
            display_backend,
            'select',
            side_effect=RuntimeError('x') if fails else None,
            return_value=display_backend.NecBackend(),
        ),
        mock.patch(
            'anthias_common.utils.connect_to_redis',
            side_effect=RuntimeError('no redis') if fails else None,
            return_value=mock.MagicMock(),
        ),
    ):
        viewer._select_display_backend()
    assert not viewer._display_backend_selecting.is_set()


def test_viewer_withdraws_the_backend_before_subscribing() -> None:
    """main() drops the previous run's backend and gates display
    commands before the subscriber can deliver any."""
    import anthias_viewer as viewer

    order: list[str] = []
    client = mock.MagicMock()
    client.delete.side_effect = lambda key: order.append(f'delete {key}')

    class Subscriber:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def start(self) -> None:
            assert viewer._display_backend_selecting.is_set()
            order.append('subscribe')
            raise SystemExit

    with (
        mock.patch.object(viewer, 'setup'),
        mock.patch.object(viewer, 'ViewerSubscriber', Subscriber),
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=client
        ),
        pytest.raises(SystemExit),
    ):
        viewer.main()
    viewer._display_backend_selecting.clear()
    assert order == [f'delete {display_backend.BACKEND_KEY}', 'subscribe']


def test_withdrawing_the_backend_never_raises() -> None:
    import anthias_viewer as viewer

    with mock.patch(
        'anthias_common.utils.connect_to_redis',
        side_effect=RuntimeError('no redis'),
    ):
        viewer._withdraw_display_backend()


def test_viewer_invalidates_the_backend_after_selection_fails() -> None:
    import anthias_viewer as viewer

    redis_client = _redis({display_backend.BACKEND_KEY: b'nec'})
    with (
        mock.patch.object(
            display_backend, 'select', side_effect=RuntimeError('failed')
        ),
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=redis_client
        ),
    ):
        viewer._select_display_backend()
    redis_client.set.assert_called_once_with(
        display_backend.BACKEND_KEY, 'none'
    )


@pytest.mark.parametrize(
    ('backend', 'adapters', 'published'),
    [('nec', [], 'nec'), ('cec', [object()], 'cec'), ('cec', [], 'none')],
)
def test_viewer_publishes_the_backend(
    backend: str, adapters: list[object], published: str
) -> None:
    import anthias_viewer as viewer

    chosen = (
        display_backend.NecBackend()
        if backend == 'nec'
        else display_backend.CecBackend()
    )
    with (
        mock.patch.object(display_backend, 'select', return_value=chosen),
        mock.patch.object(cec.CecAdapter, 'enumerate', return_value=adapters),
        mock.patch.object(display_backend, 'publish') as publish,
    ):
        viewer._select_display_backend()
    publish.assert_called_once_with(published)


def test_viewer_backend_selection_never_raises() -> None:
    import anthias_viewer as viewer

    with mock.patch.object(
        display_backend, 'select', side_effect=RuntimeError('x')
    ):
        viewer._select_display_backend()


def test_viewer_registers_the_diagnostics_command() -> None:
    import anthias_viewer as viewer

    assert 'display_diagnostics' in viewer.commands


# ---------------------------------------------------------------------------
# Server side
# ---------------------------------------------------------------------------


def _redis(values: dict[str, Any]) -> mock.MagicMock:
    client = mock.MagicMock()
    client.get.side_effect = values.get
    return client


def test_diagnostics_runs_off_the_subscriber_with_one_snapshot_at_a_time() -> (
    None
):
    import anthias_viewer as viewer

    started = threading.Event()
    release = threading.Event()

    def collect(correlation_id: str) -> None:
        assert correlation_id == 'first'
        started.set()
        release.wait(timeout=2)

    with (
        mock.patch.object(
            viewer, '_reply_display_diagnostics', side_effect=collect
        ),
        mock.patch.object(viewer.reply_sender, 'send') as send,
    ):
        try:
            viewer.commands['display_diagnostics']('first')
            assert started.wait(timeout=1)
            viewer.commands['display_diagnostics']('second')
            assert send.call_args.args[0] == 'second'
            assert send.call_args.args[1]['error'] == 'busy'
        finally:
            release.set()
            assert viewer._display_diagnostics_lock.acquire(timeout=1)
            viewer._display_diagnostics_lock.release()


@pytest.mark.parametrize(
    ('values', 'expected'),
    [
        ({cec_client.BACKEND_KEY: b'nec'}, True),
        (
            {
                cec_client.BACKEND_KEY: b'none',
                cec_client.CEC_AVAILABLE_KEY: b'0',
            },
            False,
        ),
        ({cec_client.CEC_AVAILABLE_KEY: b'1'}, True),
        ({}, False),
    ],
)
def test_available_counts_a_sharp_nec_display(
    values: dict[str, Any], expected: bool
) -> None:
    with mock.patch(
        'anthias_server.lib.cec_client.connect_to_redis',
        return_value=_redis(values),
    ):
        assert cec_client.available() is expected


def test_reply_budget_covers_the_nec_worst_case() -> None:
    assert cec_client.REPLY_TIMEOUT_MS > necpd.MAX_OPERATION_S * 1000


def test_diagnostics_reply_outlives_the_wait_which_covers_the_snapshot() -> (
    None
):
    from anthias_server import settings as settings_module

    snapshot_s = necpd._LOCK_WAIT_S + necpd.SNAPSHOT_TIMEOUT_S
    wait_s = cec_client.DIAGNOSTICS_TIMEOUT_MS / 1000
    assert snapshot_s < wait_s < settings_module.REPLY_TTL_S


def test_client_diagnostics_asks_the_viewer() -> None:
    with mock.patch.object(
        cec_client, '_ask', return_value={'backend': 'nec', 'data': {}}
    ) as ask:
        assert cec_client.diagnostics()['backend'] == 'nec'
    ask.assert_called_once_with(
        'display_diagnostics', cec_client.DIAGNOSTICS_TIMEOUT_MS
    )


def test_refresh_caches_the_report() -> None:
    from anthias_server.lib import diagnostics

    client = mock.MagicMock()
    with (
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=client
        ),
        mock.patch.object(cec_client, 'backend', return_value='nec'),
        mock.patch.object(
            cec_client,
            'diagnostics',
            return_value={'backend': 'nec', 'data': {'power': 'on'}},
        ),
    ):
        report = diagnostics.refresh_display_diagnostics()
    assert report is not None
    assert report['data'] == {'power': 'on'}
    key, raw = client.set.call_args.args
    assert key == diagnostics.DISPLAY_DIAGNOSTICS_KEY
    assert json.loads(raw)['data'] == {'power': 'on'}


@pytest.mark.parametrize(
    ('reply', 'error'),
    [
        ({'backend': 'nec', 'error': 'gone'}, 'Something went wrong'),
        (cec_client.ViewerUnavailableError('silent'), "isn't responding"),
    ],
)
def test_refresh_records_why_there_is_no_report(
    reply: Any, error: str
) -> None:
    from anthias_server.lib import diagnostics

    client = mock.MagicMock()
    kwargs = (
        {'side_effect': reply}
        if isinstance(reply, Exception)
        else {'return_value': reply}
    )
    with (
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=client
        ),
        mock.patch.object(cec_client, 'backend', return_value='nec'),
        mock.patch.object(cec_client, 'diagnostics', **kwargs),
    ):
        report = diagnostics.refresh_display_diagnostics()
    assert report is not None
    assert error in report['error']
    assert 'gone' not in report['error']
    assert 'silent' not in report['error']


@pytest.mark.parametrize(
    'cached',
    [{'backend': 'nec', 'data': {'power': 'on'}, 'updated_at': 'then'}, None],
)
def test_refresh_keeps_the_last_report_when_preempted(
    cached: dict[str, Any] | None,
) -> None:
    from anthias_server.lib import diagnostics

    client = mock.MagicMock()
    client.get.return_value = json.dumps(cached) if cached else None
    with (
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=client
        ),
        mock.patch.object(cec_client, 'backend', return_value='nec'),
        mock.patch.object(
            cec_client,
            'diagnostics',
            return_value={'backend': 'nec', 'preempted': True},
        ),
    ):
        assert diagnostics.refresh_display_diagnostics() == cached
    client.set.assert_not_called()
    client.delete.assert_not_called()


def test_refresh_clears_the_report_on_other_backends() -> None:
    from anthias_server.lib import diagnostics

    client = mock.MagicMock()
    with (
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=client
        ),
        mock.patch.object(cec_client, 'backend', return_value='cec'),
        mock.patch.object(cec_client, 'diagnostics') as ask,
    ):
        assert diagnostics.refresh_display_diagnostics() is None
    client.delete.assert_called_once_with(diagnostics.DISPLAY_DIAGNOSTICS_KEY)
    ask.assert_not_called()


@pytest.mark.parametrize(
    ('cached', 'backend', 'expected_data'),
    [
        ({'backend': 'nec', 'data': {'power': 'on'}}, 'nec', {'power': 'on'}),
        ({'backend': 'nec', 'data': {'power': 'on'}}, 'cec', None),
        ({'backend': 'cec', 'data': {'power': 'on'}}, 'nec', None),
        (None, 'nec', None),
        ('not json', 'nec', None),
    ],
)
def test_get_display_diagnostics(
    cached: Any, backend: str, expected_data: Any
) -> None:
    from anthias_server.lib import diagnostics

    client = mock.MagicMock()
    client.get.return_value = (
        json.dumps(cached) if isinstance(cached, dict) else cached
    )
    with (
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=client
        ),
        mock.patch.object(cec_client, 'backend', return_value=backend),
    ):
        assert diagnostics.get_display_diagnostics() == {
            'backend': backend,
            'data': expected_data,
        }


def test_refresh_rejects_a_reply_from_a_different_backend() -> None:
    from anthias_server.lib import diagnostics

    client = mock.MagicMock()
    with (
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=client
        ),
        mock.patch.object(cec_client, 'backend', return_value='nec'),
        mock.patch.object(
            cec_client,
            'diagnostics',
            return_value={'backend': 'cec', 'data': {'power': 'on'}},
        ),
    ):
        assert diagnostics.refresh_display_diagnostics() is None
    client.set.assert_not_called()
    client.delete.assert_called_once_with(diagnostics.DISPLAY_DIAGNOSTICS_KEY)


def test_celery_task_refreshes_and_survives_the_soft_limit() -> None:
    from celery.exceptions import SoftTimeLimitExceeded

    from anthias_server import celery_tasks

    with mock.patch(
        'anthias_server.lib.diagnostics.refresh_display_diagnostics'
    ) as refresh:
        celery_tasks.refresh_display_diagnostics()
        refresh.side_effect = SoftTimeLimitExceeded()
        celery_tasks.refresh_display_diagnostics()
    assert refresh.call_count == 2


def test_display_health_rows() -> None:
    from anthias_server.app import page_context

    report = {
        'backend': 'nec',
        'updated_at': '2026-12-17T00:00:00+00:00',
        'data': {
            'power': 'on',
            'model': 'MA551',
            'serial_number': {'error': 'not supported'},
            'firmware': ['R2.000'],
            'self_diagnosis': [
                {
                    'code': 0x80,
                    'text': 'Cooling fan-1 abnormality',
                    'ok': False,
                }
            ],
            'temperatures': [{'sensor': 1, 'celsius': 35.5}],
            'fans': [{'fan': 1, 'status': 'Error', 'ok': False}],
            'power_on_hours': 1234.5,
            'total_operating_hours': {'error': 'no reply'},
            'lan_ip': '192.0.2.10',
        },
    }
    with mock.patch(
        'anthias_server.lib.diagnostics.get_display_diagnostics',
        return_value=report,
    ):
        health = page_context._display_health()
    rows = {label: (value, level) for label, value, level in health['rows']}
    assert health['backend_label'] == 'Sharp/NEC control'
    assert rows['Model'] == ('MA551', None)
    assert 'Serial number' not in rows
    assert rows['Self-diagnosis'] == ('Cooling fan-1 abnormality', 'fail')
    assert rows['Temperature sensor 1'] == ('35.5 °C', 'ok')
    assert rows['Fan 1'] == ('Error', 'fail')
    assert rows['Power-on hours'] == ('1,234.5', None)
    assert 'Operating hours' not in rows


def _health_rows(data: dict[str, Any]) -> dict[str, tuple[str, str]]:
    from anthias_server.app import page_context

    report = {'backend': 'nec', 'data': {'power': 'on', **data}}
    with mock.patch(
        'anthias_server.lib.diagnostics.get_display_diagnostics',
        return_value=report,
    ):
        health = page_context._display_health()
    return {label: (value, level) for label, value, level in health['rows']}


@pytest.mark.parametrize(
    ('celsius', 'level'),
    [
        (41.5, 'ok'),
        (59.9, 'ok'),
        (60, 'warn'),
        (69.5, 'warn'),
        (70, 'fail'),
        (82.0, 'fail'),
    ],
)
def test_temperature_rows_use_the_shared_thresholds(
    celsius: float, level: str
) -> None:
    from anthias_common import display_stats

    data = {'temperatures': [{'sensor': 2, 'celsius': celsius}]}
    rows = _health_rows(data)
    assert rows['Temperature sensor 2'] == (f'{float(celsius)} °C', level)
    # The card, the GA4 bucket and the Sentry tag share one rule.
    assert display_stats.health_levels(data)['temp_worst'] == level


@pytest.mark.parametrize(
    'temperatures',
    [{'error': 'command not supported by this display'}, []],
)
def test_unsupported_temperature_is_stated(temperatures: Any) -> None:
    rows = _health_rows({'temperatures': temperatures})
    assert rows['Temperature'] == (
        'Not reported by this display',
        'unsupported',
    )


def test_the_displays_own_temperature_fault_wins() -> None:
    data = {
        'self_diagnosis': [
            {
                'code': 0xA1,
                'text': 'Temperature abnormality - half brightness',
                'ok': False,
            }
        ],
        'temperatures': [{'sensor': 1, 'celsius': 45.0}],
    }
    rows = _health_rows(data)
    assert rows['Temperature sensor 1'] == ('45.0 °C', 'fail')
    # Without a reading, the fault still shows.
    rows = _health_rows({**data, 'temperatures': {'error': 'no reply'}})
    assert rows['Temperature'] == ('Reported by the display', 'fail')


def test_a_user_set_temperature_alarm_is_a_warning() -> None:
    rows = _health_rows(
        {
            'self_diagnosis': [{'code': 0xA2, 'text': 'x', 'ok': False}],
            'temperatures': [{'sensor': 1, 'celsius': 40.0}],
        }
    )
    assert rows['Temperature sensor 1'] == ('40.0 °C', 'warn')
    # The self-diagnosis row agrees with the temperature row.
    assert rows['Self-diagnosis'] == ('x', 'warn')


@pytest.mark.parametrize(
    ('codes', 'level'),
    [
        ([(0x00, True)], 'ok'),
        ([(0xA2, False)], 'warn'),
        ([(0xA2, False), (0x80, False)], 'fail'),
        ([(0x72, False)], 'fail'),
    ],
)
def test_self_diagnosis_row_level(
    codes: list[tuple[int, bool]], level: str
) -> None:
    rows = _health_rows(
        {
            'self_diagnosis': [
                {'code': code, 'text': f'{code:#x}', 'ok': ok}
                for code, ok in codes
            ]
        }
    )
    assert rows['Self-diagnosis'][1] == level


def test_the_displays_own_fan_fault_marks_that_fan() -> None:
    rows = _health_rows(
        {
            'self_diagnosis': [
                {
                    'code': 0x81,
                    'text': 'Cooling fan-2 abnormality',
                    'ok': False,
                }
            ],
            'fans': [
                {'fan': 1, 'status': 'On', 'ok': True},
                {'fan': 2, 'status': 'On', 'ok': True},
            ],
        }
    )
    # The display says fan 2 is faulty even though it reads On.
    assert rows['Fan 2'] == ('On', 'fail')
    assert rows['Fan 1'] == ('On', 'ok')
    assert rows['Self-diagnosis'] == ('Cooling fan-2 abnormality', 'fail')


def test_a_compute_module_fan_fault_shows_on_self_diagnosis() -> None:
    rows = _health_rows(
        {
            'self_diagnosis': [{'code': 0x83, 'text': 'x', 'ok': False}],
            'fans': [{'fan': 1, 'status': 'On', 'ok': True}],
        }
    )
    assert rows['Fan 1'] == ('On', 'ok')
    assert rows['Self-diagnosis'] == ('x', 'fail')


def test_display_health_never_breaks_the_page() -> None:
    from anthias_server.app import page_context

    with mock.patch(
        'anthias_server.lib.diagnostics.get_display_diagnostics',
        side_effect=RuntimeError('redis down'),
    ):
        health = page_context._display_health()
    assert health['backend'] == 'none'
    assert health['rows'] == []


@pytest.mark.parametrize(
    ('mode', 'expected'),
    [
        ('nec', 'No Sharp/NEC display answered'),
        ('cec', 'No HDMI-CEC adapter detected'),
        ('auto', 'No HDMI-CEC adapter or Sharp/NEC, Samsung or LG display'),
    ],
)
def test_no_display_control_message_names_the_configured_backend(
    conf: dict[str, Any], mode: str, expected: str
) -> None:
    conf['display_control'] = mode
    assert diagnostics.no_display_control_message().startswith(expected)


@pytest.mark.django_db
def test_display_power_api_503_names_the_configured_backend() -> None:
    from django.urls import reverse
    from rest_framework.test import APIClient

    from anthias_server.settings import settings

    with (
        mock.patch.dict(settings, {'display_control': 'nec'}),
        mock.patch.object(diagnostics, 'cec_available', return_value=False),
    ):
        response = APIClient().post(
            reverse('api:display_power_v2', args=['off'])
        )
    assert response.status_code == 503
    assert 'Sharp/NEC' in response.data['message']
    assert 'HDMI-CEC' not in response.data['message']


def test_viewer_backend_fallback_never_raises() -> None:
    """Clearing the backend after a failed selection is best-effort too:
    whatever ``publish`` raises must not stop the viewer starting."""
    import anthias_viewer as viewer

    with (
        mock.patch.object(
            display_backend, 'select', side_effect=RuntimeError('select')
        ),
        mock.patch.object(
            display_backend, 'publish', side_effect=ValueError('publish')
        ) as publish,
    ):
        viewer._select_display_backend()
    publish.assert_called_once_with('none')
