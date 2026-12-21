"""Sentry reporting for display control, against a mocked transport.

Each test binds a real ``sentry_sdk.Client`` whose transport keeps the
events in a list, so what is asserted is what would leave the device.
"""

import errno
import logging
from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from anthias_server.lib import (
    cec,
    display_backend,
    display_telemetry,
    necpd,
)

native = pytest.importorskip('anthias_native.necpd')

_SELECTION_TAGS = ('display_backend', 'compute_module', 'cm_generation')


@pytest.fixture(autouse=True)
def _restore_active_backend() -> Iterator[None]:
    """Selection replaces the module-level backend; put it back."""
    with mock.patch.object(
        display_backend, '_active', display_backend._active
    ):
        yield


class _Capture(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        event = envelope.get_event()
        if event is not None:
            self.events.append(dict(event))


@pytest.fixture
def events() -> Iterator[list[dict[str, Any]]]:
    transport = _Capture()
    client = sentry_sdk.Client(
        dsn='https://public@sentry.invalid/1',
        transport=transport,
        default_integrations=False,
    )
    display_telemetry.reset()
    with sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        scope.clear_breadcrumbs()
        sentry_sdk.get_current_scope().clear_breadcrumbs()
        yield transport.events
    display_telemetry.reset()
    global_scope = sentry_sdk.get_global_scope()
    for tag in _SELECTION_TAGS:
        global_scope.remove_tag(tag)


@pytest.fixture
def conf() -> Iterator[dict[str, Any]]:
    values = {
        'display_control': 'auto',
        'nec_display_target': '/dev/does-not-exist-necpd',
        'nec_monitor_id': '7',
    }
    with mock.patch('anthias_server.settings.settings', values):
        yield values


def _exception_types(event: dict[str, Any]) -> list[str]:
    return [v['type'] for v in event['exception']['values']]


def test_a_transport_failure_is_an_event_with_tags_and_its_cause(
    events: list[dict[str, Any]], conf: dict[str, Any]
) -> None:
    display_telemetry.record_selection(
        {
            'backend': 'nec',
            'compute_module': 'CM4',
            'nec_target': conf['nec_display_target'],
            'nec_monitor_id': '7',
        }
    )
    display_telemetry.record_identity(
        {'model': 'MA551', 'firmware': ['R2.000', 'R1.000']}
    )
    try:
        necpd.power_status()
    except necpd.errors() as exc:
        display_telemetry.report(exc, operation='power_status', backend='nec')
    (event,) = events
    # The OSError (errno kept) is the cause, so the chain says why.
    assert _exception_types(event) == [
        'FileNotFoundError',
        'NecTransportError',
    ]
    assert (
        event['tags'].items()
        >= {
            'display_backend': 'nec',
            'compute_module': 'true',
            'cm_generation': 'cm4',
            'nec_target': '/dev/<redacted>',
            'nec_monitor_id': '7',
            'display_model': 'MA551',
            'display_firmware': 'R2.000,R1.000',
            'display_operation': 'power_status',
            'necpd_version': native.NECPD_VERSION,
        }.items()
    )
    assert event['fingerprint'] == [
        'display-control',
        'nec',
        'power_status',
        'NecTransportError',
    ]
    assert event['contexts']['display']['held_back_since_last'] == 0


def test_native_errors_say_what_failed(conf: dict[str, Any]) -> None:
    with pytest.raises(native.NecTransportError) as caught:
        native.diagnostics(conf['nec_display_target'])
    assert caught.value.operation == 'diagnostics'
    # Failed while opening, before any command went out.
    assert caught.value.command is None
    assert isinstance(caught.value.__cause__, FileNotFoundError)
    assert caught.value.__cause__.errno == errno.ENOENT


@pytest.mark.parametrize(
    'exc',
    [
        native.NecNotSupportedError('command not supported'),
        native.NecTimeoutError('no reply within the timeout'),
        native.NecCancelledError('cancelled'),
        necpd.NecBusyError('another display command is in progress'),
        necpd.NecPreemptedError('diagnostics cancelled'),
        necpd.NecUnavailableError('no Sharp/NEC display target'),
        cec.CecBusyError('CEC bus busy'),
    ],
    ids=lambda exc: type(exc).__name__,
)
def test_expected_states_are_breadcrumbs_not_events(
    events: list[dict[str, Any]], exc: BaseException
) -> None:
    display_telemetry.report(exc, operation='set_power', backend='nec')
    assert events == []
    # It rides along on the next real event instead.
    display_telemetry.report(
        native.NecProtocolError('unexpected reply'),
        operation='set_power',
        backend='nec',
    )
    (event,) = events
    crumbs = [
        c for c in event['breadcrumbs']['values'] if c['category'] == 'display'
    ]
    assert len(crumbs) == 1
    assert type(exc).__name__ in crumbs[0]['message']


@pytest.mark.parametrize(
    'exc',
    [
        native.NecProtocolError('reply BCC mismatch'),
        native.NecPanicError('diagnostics panicked: index out of bounds'),
        ImportError('cannot open shared object file'),
        OSError(errno.EIO, 'I/O error'),
    ],
    ids=lambda exc: type(exc).__name__,
)
def test_faults_are_events(
    events: list[dict[str, Any]], exc: BaseException
) -> None:
    display_telemetry.report(exc, operation='diagnostics', backend='nec')
    (event,) = events
    assert _exception_types(event)[-1] == type(exc).__name__


def test_repeats_are_held_back_then_counted(
    events: list[dict[str, Any]], conf: dict[str, Any]
) -> None:
    now = [1000.0]
    with mock.patch.object(
        display_telemetry, '_clock', side_effect=lambda: now[0]
    ):
        for _ in range(3):
            try:
                necpd.power_status()
            except necpd.errors() as exc:
                display_telemetry.report(
                    exc, operation='power_status', backend='nec'
                )
        assert len(events) == 1
        now[0] += display_telemetry.REPORT_INTERVAL_S
        try:
            necpd.power_status()
        except necpd.errors() as exc:
            display_telemetry.report(
                exc, operation='power_status', backend='nec'
            )
    assert len(events) == 2
    assert events[1]['contexts']['display']['held_back_since_last'] == 2
    crumbs = events[1]['breadcrumbs']['values']
    assert sum('repeat, not reported' in c['message'] for c in crumbs) == 2


def test_different_failures_are_not_held_back_together(
    events: list[dict[str, Any]],
) -> None:
    display_telemetry.report(
        native.NecProtocolError('x'), operation='power_status', backend='nec'
    )
    display_telemetry.report(
        native.NecProtocolError('x'), operation='diagnostics', backend='nec'
    )
    display_telemetry.report(
        native.NecTransportError('x'), operation='diagnostics', backend='nec'
    )
    assert len(events) == 3


def test_an_incomplete_snapshot_is_one_warning_per_interval(
    events: list[dict[str, Any]],
) -> None:
    reason = 'stopped at serial_number: no reply within the timeout'
    display_telemetry.report_incomplete_snapshot(reason)
    display_telemetry.report_incomplete_snapshot(reason)
    (event,) = events
    assert event['level'] == 'warning'
    assert event['fingerprint'][-1] == 'stopped at serial_number'
    assert event['contexts']['display']['reason'] == reason
    assert event['tags']['display_operation'] == 'diagnostics'


def test_diagnostics_reports_an_incomplete_snapshot(
    conf: dict[str, Any],
) -> None:
    report = {
        'power': 'on',
        'model': 'MA551',
        'incomplete': 'stopped at fans: no reply within the timeout',
    }
    with (
        mock.patch.object(native, 'diagnostics', return_value=report),
        mock.patch.object(necpd, 'detect', return_value={}),
        mock.patch.object(
            display_telemetry, 'report_incomplete_snapshot'
        ) as incomplete,
    ):
        necpd.diagnostics()
    incomplete.assert_called_once_with(report['incomplete'])
    assert display_telemetry.context('x')['display_model'] == 'MA551'


@pytest.mark.parametrize(
    ('error', 'reported'),
    [
        (OSError(errno.ENONET, 'Machine is not on the network'), False),
        (OSError(errno.EBUSY, 'Device or resource busy'), False),
        (TimeoutError('CEC ioctl timed out'), False),
        (OSError(errno.EIO, 'Input/output error'), True),
    ],
    ids=['ENONET', 'EBUSY', 'timeout', 'EIO'],
)
def test_cec_adapter_failures(
    events: list[dict[str, Any]], error: OSError, reported: bool
) -> None:
    try:
        raise error
    except OSError as exc:
        cec.report_adapter_failure('query', '/dev/cec0', exc)
    assert len(events) == int(reported)
    if reported:
        assert events[0]['tags']['display_backend'] == 'cec'
        assert events[0]['tags']['display_operation'] == 'cec_query:/dev/cec0'


def test_cec_busy_query_raises_busy() -> None:
    from anthias_native import cec as native_cec

    with (
        mock.patch.object(native_cec, 'power_status', return_value=None),
        pytest.raises(cec.CecBusyError),
    ):
        cec.power_status()


@pytest.mark.parametrize(
    ('target', 'sent'),
    [
        ('/dev/ttyS0', '/dev/ttyS0'),
        ('/dev/ttyAMA0', '/dev/ttyAMA0'),
        (
            '/dev/serial/by-id/usb-FTDI_FT232R_A50285BI-if00-port0',
            '/dev/<redacted>',
        ),
        ('/dev/pts/3', '/dev/<redacted>'),
        ('tcp://192.0.2.10', 'tcp://<redacted>:7142'),
        ('tcp://display.example:7000', 'tcp://<redacted>:7000'),
        ('192.0.2.10:7142', 'tcp://<redacted>:7142'),
        ('tcp://[2001:db8::1]:7142', 'tcp://<redacted>:7142'),
        ('', 'none'),
        (None, 'none'),
    ],
)
def test_lan_hosts_are_redacted(target: str | None, sent: str) -> None:
    assert display_telemetry.redact_target(target) == sent


def test_selection_is_logged_once_and_tags_later_events(
    events: list[dict[str, Any]],
    conf: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    conf['nec_display_target'] = ''
    detection = {
        'model': 'Raspberry Pi Compute Module 4 Rev 1.0',
        'compute_module': 'CM4',
        'serial_port': '/dev/ttyS0',
        'method': 'device tree',
        'warnings': ['kernel console on the UART'],
    }
    with (
        mock.patch.object(necpd, 'detect', return_value=detection),
        mock.patch.object(necpd, 'probe', return_value=True),
        caplog.at_level(logging.INFO, logger='anthias_server.lib'),
    ):
        display_backend.select()
        summary = display_backend.log_selection('nec', 0)
    lines = [r for r in caplog.records if 'Display control selected' in r.msg]
    assert len(lines) == 1
    assert lines[0].__dict__['display_selection'] == summary
    message = lines[0].getMessage()
    for fragment in (
        "backend='nec'",
        "compute_module='CM4'",
        "uart='/dev/ttyS0'",
        "nec_target_source='detected'",
        "nec_monitor_id='7'",
        'kernel console on the UART',
    ):
        assert fragment in message
    global_tags = sentry_sdk.get_global_scope()._tags
    assert global_tags['compute_module'] == 'true'
    assert global_tags['cm_generation'] == 'cm4'
    display_telemetry.report(
        native.NecProtocolError('x'), operation='diagnostics'
    )
    assert events[0]['tags']['nec_target'] == '/dev/ttyS0'
    assert events[0]['tags']['display_backend'] == 'nec'


def test_a_failed_selection_is_an_event(
    events: list[dict[str, Any]],
) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(
            display_backend, 'select', side_effect=RuntimeError('boom')
        ),
        mock.patch('anthias_common.utils.connect_to_redis'),
    ):
        viewer._select_display_backend()
    (event,) = events
    assert _exception_types(event) == ['RuntimeError']
    assert event['tags']['display_operation'] == 'select_backend'


def test_viewer_reports_a_failed_power_command(
    events: list[dict[str, Any]], conf: dict[str, Any]
) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(
            display_backend, '_active', display_backend.NecBackend()
        ),
        mock.patch.object(viewer, 'reply_sender') as sender,
    ):
        viewer._reply_cec_set_power('corr', on=True)
    assert 'error' in sender.send.call_args.args[1]
    (event,) = events
    assert event['tags']['display_operation'] == 'set_power'
    assert _exception_types(event)[-1] == 'NecTransportError'


def test_viewer_busy_is_not_an_event(events: list[dict[str, Any]]) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(
            display_backend, '_active', display_backend.NecBackend()
        ),
        mock.patch.object(
            necpd, 'set_power', side_effect=necpd.NecBusyError('busy')
        ),
        mock.patch.object(viewer, 'reply_sender'),
    ):
        viewer._reply_cec_set_power('corr', on=True)
    assert events == []


def test_reporting_never_raises(events: list[dict[str, Any]]) -> None:
    with mock.patch.object(
        display_telemetry, 'context', side_effect=RuntimeError('bug')
    ):
        display_telemetry.report(native.NecProtocolError('x'), operation='x')
        display_telemetry.report_incomplete_snapshot('stopped at x: y')
    assert events == []


def test_a_failed_selection_refuses_commands_instead_of_using_cec(
    events: list[dict[str, Any]],
) -> None:
    import anthias_viewer as viewer

    with (
        mock.patch.object(
            display_backend, '_active', display_backend.CecBackend()
        ),
        mock.patch.object(
            display_backend, 'select', side_effect=RuntimeError('boom')
        ),
        mock.patch('anthias_common.utils.connect_to_redis'),
        mock.patch.object(cec, 'set_power') as cec_power,
        mock.patch.object(viewer, 'reply_sender') as sender,
    ):
        viewer._select_display_backend()
        assert display_backend.active().name == 'none'
        viewer._reply_cec_set_power('power', on=True)
        viewer._reply_cec_status('status')
    cec_power.assert_not_called()
    power_reply = sender.send.call_args_list[0].args[1]
    assert power_reply['error'] == 'unknown'
    status_reply = sender.send.call_args_list[1].args[1]
    assert status_reply['status'] == 'error'
    # Only the selection failure itself is an event.
    assert len(events) == 1


def test_no_cec_adapter_publishes_none_but_still_blanks_locally(
    events: list[dict[str, Any]],
) -> None:
    import anthias_viewer as viewer

    cec_backend = display_backend.CecBackend()
    with (
        mock.patch.object(display_backend, '_active', cec_backend),
        mock.patch.object(display_backend, 'select', return_value=cec_backend),
        mock.patch.object(cec.CecAdapter, 'enumerate', return_value=[]),
        mock.patch.object(display_backend, 'publish') as publish,
        mock.patch.object(cec, 'set_power', return_value=(0, 0)),
        mock.patch.object(viewer, 'reply_sender') as sender,
    ):
        viewer._select_display_backend()
        assert display_backend.active().name == 'cec'
        viewer._reply_cec_set_power('power', on=False)
    publish.assert_called_once_with('none')
    reply = sender.send.call_args.args[1]
    assert 'error' not in reply
    assert (reply['acknowledged'], reply['attempted']) == (0, 0)
    assert events == []


def test_a_failing_selection_log_keeps_the_published_backend() -> None:
    import anthias_viewer as viewer

    client = mock.MagicMock()
    with (
        mock.patch.object(
            display_backend,
            'select',
            return_value=display_backend.NecBackend(),
        ),
        mock.patch.object(
            display_backend, 'log_selection', side_effect=RuntimeError('log')
        ),
        mock.patch(
            'anthias_common.utils.connect_to_redis', return_value=client
        ),
    ):
        viewer._select_display_backend()
    client.set.assert_called_once_with(display_backend.BACKEND_KEY, 'nec')


def test_a_configured_lan_target_is_never_sent_raw(
    events: list[dict[str, Any]], conf: dict[str, Any]
) -> None:
    conf['nec_display_target'] = 'tcp://admin@display.example:7142'
    with (
        mock.patch.object(necpd, 'detect', return_value={}),
        mock.patch.object(necpd, 'probe', return_value=True),
    ):
        display_backend.select()
        summary = display_backend.log_selection('nec', 0)
    assert summary['nec_target'] == 'tcp://<redacted>:7142'
    display_telemetry.report(
        native.NecProtocolError('x'), operation='diagnostics'
    )
    assert events[0]['tags']['nec_target'] == 'tcp://<redacted>:7142'
    assert 'display.example' not in str(events[0])


def test_recording_never_raises() -> None:
    bad: Any = object()
    display_telemetry.record_identity(bad)
    display_telemetry.record_selection(bad)


def test_a_cec_failure_without_errno_is_reported_not_raised(
    events: list[dict[str, Any]],
) -> None:
    odd: Any = RuntimeError('not an OSError')
    display_telemetry.report_cec_adapter_failure('query', '/dev/cec0', odd)
    assert len(events) == 1


# --- GA4 counters (anthias_common.display_stats) ------------------------


@pytest.fixture
def stats_redis() -> Iterator[Any]:
    from tests.test_display_stats import FakeHashRedis

    fake = FakeHashRedis()
    with mock.patch(
        'anthias_common.utils.connect_to_redis', return_value=fake
    ):
        yield fake


@pytest.mark.parametrize(
    ('exc', 'category'),
    [
        (lambda: native.NecTransportError('port gone'), 'err_transport'),
        (lambda: native.NecTimeoutError('no reply'), 'err_transport'),
        (lambda: native.NecProtocolError('bad BCC'), 'err_protocol'),
        (lambda: native.NecPanicError('panic'), 'err_protocol'),
        (lambda: native.NecNotSupportedError('A:01D6'), 'err_unsupported'),
        (lambda: necpd.NecBusyError('busy'), 'err_busy'),
        (lambda: cec.CecBusyError('busy'), 'err_busy'),
        (lambda: OSError(errno.EBUSY, 'busy'), 'err_busy'),
        (lambda: OSError(errno.EIO, 'io'), 'err_transport'),
        (lambda: OSError(errno.ENONET, 'no address'), None),
        (lambda: necpd.NecPreemptedError('power'), None),
        (lambda: display_backend.DisplayUnavailableError('x'), None),
    ],
)
def test_error_categories(exc: Any, category: str | None) -> None:
    assert display_telemetry.error_category(exc()) == category


def test_each_reported_failure_is_counted(
    events: list[dict[str, Any]], stats_redis: Any
) -> None:
    from anthias_common import display_stats

    display_telemetry.report(necpd.NecBusyError('busy'), operation='x')
    display_telemetry.report(native.NecProtocolError('bcc'), operation='x')
    display_telemetry.report(native.NecProtocolError('bcc'), operation='x')
    stats = display_stats.snapshot(stats_redis)
    assert stats['err_busy'] == 1
    # Counted even when Sentry holds the repeat back.
    assert stats['err_protocol'] == 2
    assert len(events) == 1


@pytest.mark.parametrize(
    ('outcome', 'counter'),
    [
        ({'model': 'MA552'}, 'snap_ok'),
        ({'incomplete': 'stopped at fans: timeout'}, 'snap_deadline'),
        (necpd.NecPreemptedError('power'), 'snap_preempted'),
        (OSError(errno.EIO, 'gone'), 'snap_failed'),
    ],
)
def test_viewer_counts_snapshot_outcomes(
    events: list[dict[str, Any]],
    stats_redis: Any,
    outcome: Any,
    counter: str,
) -> None:
    import anthias_viewer as viewer
    from anthias_common import display_stats

    backend = mock.Mock(name='backend')
    backend.name = 'nec'
    backend.errors.return_value = (OSError,)
    backend.preempted_errors.return_value = (necpd.NecPreemptedError,)
    if isinstance(outcome, BaseException):
        backend.diagnostics.side_effect = outcome
    else:
        backend.diagnostics.return_value = outcome
    with (
        mock.patch.object(display_backend, '_active', backend),
        mock.patch.object(viewer, 'reply_sender'),
    ):
        viewer._reply_display_diagnostics('corr')
    stats = display_stats.snapshot(stats_redis)
    assert stats[counter] == 1
    snaps = ('snap_ok', 'snap_failed', 'snap_preempted', 'snap_deadline')
    assert sum(stats[name] for name in snaps) == 1


@pytest.mark.parametrize(
    ('result', 'ok', 'failed'),
    [((1, 1), 1, 0), ((0, 2), 0, 1), ((0, 0), 0, 0)],
)
def test_viewer_counts_power_commands(
    stats_redis: Any, result: tuple[int, int], ok: int, failed: int
) -> None:
    import anthias_viewer as viewer
    from anthias_common import display_stats

    backend = mock.Mock(name='backend')
    backend.name = 'cec'
    backend.set_power.return_value = result
    with (
        mock.patch.object(display_backend, '_active', backend),
        mock.patch.object(viewer, 'reply_sender'),
    ):
        viewer._reply_cec_set_power('corr', on=True)
    stats = display_stats.snapshot(stats_redis)
    assert (stats['power_ok'], stats['power_failed']) == (ok, failed)


@pytest.mark.parametrize(
    ('mode', 'configured', 'found', 'published', 'outcome'),
    [
        ('auto', '', {}, 'cec', 'failed'),
        ('cec', '', {'compute_module': None}, 'cec', 'forced'),
        ('auto', '', {'compute_module': 'CM4'}, 'nec', 'nec_found'),
        ('auto', '', {'compute_module': None}, 'cec', 'not_cm'),
        ('auto', '', {'compute_module': 'CM4'}, 'cec', 'no_uart'),
        (
            'auto',
            '',
            {'compute_module': 'CM4', 'serial_port': '/dev/ttyAMA3'},
            'cec',
            'nec_absent',
        ),
        (
            'auto',
            '/dev/ttyUSB0',
            {'compute_module': None},
            'none',
            'nec_absent',
        ),
    ],
)
def test_detection_outcome(
    mode: str,
    configured: str,
    found: dict[str, Any],
    published: str,
    outcome: str,
) -> None:
    with (
        mock.patch.object(display_backend, '_mode_used', mode),
        mock.patch.object(display_backend, '_configured_target', configured),
        mock.patch.object(display_backend, '_detection', found),
    ):
        assert display_backend._detection_outcome(published) == outcome


def test_stats_failures_never_reach_display_control(
    events: list[dict[str, Any]],
) -> None:
    from anthias_common import display_stats

    with mock.patch(
        'anthias_common.utils.connect_to_redis', side_effect=OSError('down')
    ):
        display_telemetry.record_snapshot(display_stats.SNAP_OK, {'fans': []})
        display_telemetry.record_power(True)
        display_telemetry.record_selection({'backend': 'cec'})
        display_telemetry.report(necpd.NecBusyError('busy'), operation='x')
    assert events == []


def test_a_stalled_cec_command_is_an_error_reply_not_a_result(
    events: list[dict[str, Any]],
) -> None:
    """The scheduler latches any (acknowledged, attempted) reply, so a
    stalled transmit must come back as an error for it to retry."""
    from anthias_native import cec as native_cec

    import anthias_viewer as viewer

    stalled = TimeoutError(
        'CEC transmit on /dev/cec0 timed out (0 display(s) acknowledged, '
        '1 not reached)'
    )
    with (
        mock.patch.object(
            display_backend, '_active', display_backend.CecBackend()
        ),
        mock.patch.object(native_cec, 'set_power', side_effect=stalled),
        mock.patch.object(viewer, 'reply_sender') as sender,
    ):
        viewer._reply_cec_set_power('corr', on=False)
    reply = sender.send.call_args.args[1]
    assert reply['error'] == 'no-reply'
    assert reply['attempted'] == 0
    # A timeout is an expected state: a breadcrumb, not an event.
    assert events == []


def test_events_carry_the_latest_display_health(
    events: list[dict[str, Any]], conf: dict[str, Any]
) -> None:
    display_telemetry.record_identity(
        {
            'model': 'MA552',
            'temperatures': [{'sensor': 1, 'celsius': 64.0}],
            'fans': [{'fan': 1, 'ok': True}],
        }
    )
    tags = display_telemetry.context('diagnostics', backend='nec')
    assert tags['display_temp_status'] == 'warn'
    assert tags['display_fan_status'] == 'ok'
    # A later snapshot without readings drops the stale levels.
    display_telemetry.record_identity({'model': 'MA552'})
    tags = display_telemetry.context('diagnostics', backend='nec')
    assert 'display_temp_status' not in tags
    assert 'display_fan_status' not in tags
