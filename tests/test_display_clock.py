"""Keeping a Sharp/NEC display's clock in step (``lib/display_clock``).

The rules are tested with the display mocked at ``lib/necpd``'s
``read_clock``/``write_clock``; the native commands under them are
tested end to end against the fake display in ``test_necpd``.
"""

import ctypes
import logging
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

import pytest

from anthias_server.lib import display_backend, display_clock, necpd
from anthias_server.settings import settings
from tests.test_necpd import FakeDisplay

native = pytest.importorskip('anthias_native.necpd')

NEW_YORK = 'America/New_York'


# ---------------------------------------------------------------------------
# The native commands, end to end
# ---------------------------------------------------------------------------

#: 2026-12-22 (a Tuesday) 18:52, daylight saving flag off: the V404's
#: clock as found, 11 h 36 min behind.
CLOCK_READ = ((b'A', b'C211'), (b'B', b'C3111A0C1602123400'))
#: Setting 2026-12-23 06:29; the display works the weekday out itself.
CLOCK_WRITE = (
    (b'A', b'C2121A0C1700061D00'),
    (b'B', b'C312001A0C1703061D00'),
)


@pytest.fixture
def clock_display() -> Iterator[FakeDisplay]:
    fake = FakeDisplay(dict([CLOCK_READ, CLOCK_WRITE]))
    yield fake
    fake.close()


def test_native_reads_the_clock(clock_display: FakeDisplay) -> None:
    assert native.read_clock(clock_display.target) == {
        'year': 2026,
        'month': 12,
        'day': 22,
        'hour': 18,
        'minute': 52,
        'daylight_savings': 0,
    }


def test_native_sets_the_clock(clock_display: FakeDisplay) -> None:
    echoed = native.write_clock(clock_display.target, 2026, 12, 23, 6, 29, 0)
    assert echoed == {
        'year': 2026,
        'month': 12,
        'day': 23,
        'hour': 6,
        'minute': 29,
        'daylight_savings': 0,
    }
    assert CLOCK_WRITE[0] in clock_display.requests


def test_native_refuses_a_year_the_display_cannot_hold(
    clock_display: FakeDisplay,
) -> None:
    with pytest.raises(ValueError):
        native.write_clock(clock_display.target, 2100, 1, 1, 0, 0, 0)
    assert clock_display.requests == []


def test_a_display_without_a_clock_is_not_supported() -> None:
    fake = FakeDisplay({})
    try:
        with pytest.raises(native.NecNotSupportedError) as info:
            native.read_clock(fake.target)
    finally:
        fake.close()
    assert necpd.is_not_supported(info.value)
    assert not necpd.is_not_supported(TimeoutError())


def test_wrappers_return_wall_clock_times(clock_display: FakeDisplay) -> None:
    with mock.patch.object(necpd, 'target', return_value=clock_display.target):
        assert necpd.read_clock() == datetime(2026, 12, 22, 18, 52)
        assert necpd.write_clock(
            datetime(2026, 12, 23, 6, 29, 0, tzinfo=UTC)
        ) == datetime(2026, 12, 23, 6, 29)


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


class Display:
    """``necpd.read_clock``/``write_clock`` for a display showing
    ``shown``, recording what was written."""

    def __init__(self, shown: datetime) -> None:
        self.shown = shown
        self.written: list[datetime] = []

    def read(self, at: Any = None) -> datetime:
        return self.shown

    def write(self, when: datetime, at: Any = None) -> datetime:
        self.written.append(when)
        self.shown = when.replace(tzinfo=None, second=0, microsecond=0)
        return self.shown


class Clock:
    """The player's UTC clock, moved on by the ``sleep`` it hands out."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture
def synced() -> Iterator[mock.MagicMock]:
    """Network time, and the display at the default line."""
    with (
        mock.patch.object(
            display_clock, 'network_time_synced', return_value=True
        ) as patched,
        mock.patch.object(necpd, 'line', return_value=('/dev/ttyS0', '1')),
    ):
        yield patched


def _zone(name: str) -> Any:
    return mock.patch(
        'anthias_server.django_project.settings.resolve_time_zone',
        return_value=name,
    )


Sync = Callable[..., dict[str, Any]]


@pytest.fixture
def run(synced: mock.MagicMock) -> Sync:
    """Run one sync against ``display`` at UTC ``now`` in ``zone``."""

    def go(display: Display, now: datetime, zone: str = NEW_YORK) -> Any:
        clock = Clock(now)
        with (
            _zone(zone),
            mock.patch.object(necpd, 'read_clock', side_effect=display.read),
            mock.patch.object(necpd, 'write_clock', side_effect=display.write),
        ):
            outcome = display_clock.sync(clock=clock, sleep=clock.sleep)
        outcome['_slept'] = clock.slept
        return outcome

    return go


def test_nothing_is_read_until_the_player_has_network_time() -> None:
    with (
        mock.patch.object(
            display_clock, 'network_time_synced', return_value=False
        ),
        mock.patch.object(necpd, 'read_clock') as read,
        mock.patch.object(necpd, 'write_clock') as write,
    ):
        outcome = display_clock.sync()
    assert outcome['status'] == 'waiting'
    read.assert_not_called()
    write.assert_not_called()
    assert display_clock.next_delay(outcome) == display_clock.RETRY_S


@pytest.mark.parametrize(
    'shown',
    [
        # Same minute.
        datetime(2026, 12, 23, 6, 28),
        # A display in step that has not turned the minute yet.
        datetime(2026, 12, 23, 6, 27),
        # One that turned it a moment early.
        datetime(2026, 12, 23, 6, 29),
    ],
)
def test_a_display_within_a_minute_is_left_alone(
    run: Sync, shown: datetime
) -> None:
    display = Display(shown)
    outcome = run(display, datetime(2026, 12, 23, 11, 28, 0, 500_000, UTC))
    assert outcome['status'] == 'in_step'
    assert abs(outcome['drift_s']) <= display_clock.THRESHOLD_S
    assert display.written == []
    assert outcome['_slept'] == []
    assert display_clock.next_delay(outcome) == display_clock.INTERVAL_S


@pytest.mark.parametrize(
    'shown',
    [datetime(2026, 12, 23, 6, 26), datetime(2026, 12, 23, 6, 31)],
)
def test_a_display_two_minutes_off_is_set(run: Sync, shown: datetime) -> None:
    display = Display(shown)
    outcome = run(display, datetime(2026, 12, 23, 11, 28, 40, tzinfo=UTC))
    assert outcome['status'] == 'corrected'
    assert abs(outcome['drift_s']) > display_clock.THRESHOLD_S
    # Written at the turn of the minute, as the display keeps no seconds.
    assert outcome['_slept'] == [20]
    assert display.shown == datetime(2026, 12, 23, 6, 29)


def test_the_v404_twelve_hours_behind(
    run: Sync, caplog: pytest.LogCaptureFixture
) -> None:
    display = Display(datetime(2026, 12, 22, 18, 52))
    with caplog.at_level(logging.INFO, logger=display_clock.logger.name):
        outcome = run(
            display, datetime(2026, 12, 23, 11, 28, 30, 250_000, UTC)
        )
    assert outcome['status'] == 'corrected'
    assert outcome['drift_s'] == -(11 * 3600 + 36 * 60)
    assert outcome['_slept'] == [29.75]
    assert display.shown == datetime(2026, 12, 23, 6, 29)
    assert outcome['set_to'] == '2026-12-23T06:29:00'
    assert outcome['corrected_at'] == outcome['checked_at']
    assert (
        'Set the Sharp/NEC display clock from 2026-12-22 18:52 to '
        '2026-12-23 06:29 (11 h 36 min behind, EST)'
    ) in caplog.text


@pytest.mark.parametrize(
    ('zone', 'local'),
    [
        ('America/New_York', datetime(2026, 12, 23, 6, 29)),
        ('Europe/Berlin', datetime(2026, 12, 23, 12, 29)),
        ('Asia/Kolkata', datetime(2026, 12, 23, 16, 59)),
        ('UTC', datetime(2026, 12, 23, 11, 29)),
    ],
)
def test_the_display_is_set_in_the_configured_time_zone(
    run: Sync, zone: str, local: datetime
) -> None:
    display = Display(datetime(2026, 1, 1, 0, 0))
    run(display, datetime(2026, 12, 23, 11, 28, 30, tzinfo=UTC), zone)
    assert display.shown == local


@pytest.mark.parametrize(
    ('now', 'shown', 'expected'),
    [
        # Spring forward: 02:00 EST became 03:00 EDT at 07:00 UTC. A
        # display that kept standard time is an hour slow.
        (
            datetime(2026, 3, 8, 7, 30, 30, tzinfo=UTC),
            datetime(2026, 3, 8, 2, 30),
            datetime(2026, 3, 8, 3, 31),
        ),
        # Fall back: 02:00 EDT became 01:00 EST at 06:00 UTC. A display
        # that kept summer time is an hour fast.
        (
            datetime(2026, 11, 1, 6, 30, 30, tzinfo=UTC),
            datetime(2026, 11, 1, 2, 30),
            datetime(2026, 11, 1, 1, 31),
        ),
    ],
)
def test_daylight_saving_changes_are_followed(
    run: Sync, now: datetime, shown: datetime, expected: datetime
) -> None:
    display = Display(shown)
    outcome = run(display, now)
    assert outcome['status'] == 'corrected'
    assert abs(outcome['drift_s']) == 3600 - 60 * (shown.minute - 30)
    assert display.shown == expected


@pytest.mark.parametrize(
    'now',
    [
        # 01:30 EDT, the first time round.
        datetime(2026, 11, 1, 5, 30, 10, tzinfo=UTC),
        # 01:30 EST, the second.
        datetime(2026, 11, 1, 6, 30, 10, tzinfo=UTC),
    ],
)
def test_the_repeated_hour_is_in_step_both_times(
    run: Sync, now: datetime
) -> None:
    display = Display(datetime(2026, 11, 1, 1, 30))
    assert run(display, now)['status'] == 'in_step'
    assert display.written == []


def test_the_correction_reaches_the_display_it_read(
    clock_display: FakeDisplay,
) -> None:
    """A new target chosen while the correction waits for the minute
    to turn does not receive the old display's correction."""
    clock = Clock(datetime(2026, 12, 23, 11, 28, 30, tzinfo=UTC))
    configured = {'target': clock_display.target}

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        configured['target'] = 'tcp://192.0.2.99'

    with (
        _zone(NEW_YORK),
        mock.patch.object(
            display_clock, 'network_time_synced', return_value=True
        ),
        mock.patch.object(
            necpd, 'target', side_effect=lambda: configured['target']
        ),
        mock.patch.object(
            necpd, 'write_clock', wraps=necpd.write_clock
        ) as write,
    ):
        outcome = display_clock.sync(clock=clock, sleep=sleep)
    assert outcome['status'] == 'corrected'
    assert write.call_args.args[1] == (clock_display.target, '1')
    assert CLOCK_WRITE[0] in clock_display.requests


@pytest.mark.parametrize('reason', ['settings', 'network time'])
def test_a_correction_cancelled_while_waiting_writes_nothing(
    synced: mock.MagicMock, reason: str
) -> None:
    display = Display(datetime(2026, 12, 22, 18, 52))
    clock = Clock(datetime(2026, 12, 23, 11, 28, 30, tzinfo=UTC))

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if reason == 'network time':
            synced.return_value = False

    with (
        _zone(NEW_YORK),
        mock.patch.object(necpd, 'read_clock', side_effect=display.read),
        mock.patch.object(necpd, 'write_clock', side_effect=display.write),
    ):
        outcome = display_clock.sync(
            clock=clock,
            sleep=sleep,
            still_due=lambda: reason != 'settings',
        )
    assert outcome['status'] == 'cancelled'
    assert display.written == []
    # Not published: System Info keeps the last real outcome.
    assert display_clock.last() == {}
    # Look again straight away, under whatever changed.
    assert display_clock.next_delay(outcome) == 0


def test_an_unsupported_display_is_logged_once_and_not_an_error(
    synced: mock.MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    refused = native.NecNotSupportedError('null message')
    with (
        mock.patch.object(display_clock, '_unsupported_logged', False),
        mock.patch.object(necpd, 'read_clock', side_effect=refused),
        mock.patch.object(necpd, 'write_clock') as write,
        mock.patch('anthias_server.lib.display_telemetry.report') as report,
        caplog.at_level(logging.INFO, logger=display_clock.logger.name),
    ):
        first = display_clock.sync()
        second = display_clock.sync()
    assert first['status'] == second['status'] == 'unsupported'
    assert caplog.text.count('has no clock Anthias can set') == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    write.assert_not_called()
    report.assert_not_called()
    assert display_clock.next_delay(second) == display_clock.INTERVAL_S


def test_a_display_that_refuses_the_write_is_unsupported(run: Sync) -> None:
    display = Display(datetime(2026, 12, 22, 18, 52))
    refused = native.NecNotSupportedError('null message')
    with (
        mock.patch.object(display_clock, '_unsupported_logged', False),
        mock.patch.object(display, 'write', side_effect=refused),
    ):
        outcome = run(display, datetime(2026, 12, 23, 11, 28, tzinfo=UTC))
    assert outcome['status'] == 'unsupported'


def test_a_failed_read_is_retried_at_the_next_check(
    synced: mock.MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        mock.patch.object(
            necpd,
            'read_clock',
            side_effect=native.NecTimeoutError('timed out'),
        ),
        caplog.at_level(logging.WARNING, logger=display_clock.logger.name),
    ):
        outcome = display_clock.sync()
    assert outcome['status'] == 'failed'
    assert outcome['error'] == 'timed out'
    assert 'Could not read the Sharp/NEC display clock' in caplog.text
    assert display_clock.next_delay(outcome) == display_clock.INTERVAL_S


def test_a_busy_line_is_retried_within_a_minute(
    synced: mock.MagicMock,
) -> None:
    with mock.patch.object(
        necpd, 'read_clock', side_effect=necpd.NecBusyError('busy')
    ):
        outcome = display_clock.sync()
    assert outcome['status'] == 'failed'
    assert display_clock.next_delay(outcome) == display_clock.RETRY_S


def test_the_last_correction_is_kept_while_in_step(run: Sync) -> None:
    display = Display(datetime(2026, 12, 22, 18, 52))
    corrected = run(display, datetime(2026, 12, 23, 11, 28, tzinfo=UTC))
    later = run(display, datetime(2026, 12, 23, 11, 29, 30, tzinfo=UTC))
    assert later['status'] == 'in_step'
    assert later['corrected_at'] == corrected['checked_at']
    stored = display_clock.last()
    assert stored['status'] == 'in_step'
    assert stored['corrected_at'] == corrected['checked_at']


@pytest.mark.parametrize(
    ('seconds', 'words'),
    [
        (-(11 * 3600 + 36 * 60), '11 h 36 min behind'),
        (180, '3 min ahead'),
        (-(2 * 86400 + 60), '2 d 1 min behind'),
        (3600, '1 h ahead'),
        (0, 'less than a minute off'),
    ],
)
def test_drift_in_words(seconds: int, words: str) -> None:
    assert display_clock.describe_drift(seconds) == words


# ---------------------------------------------------------------------------
# Network time, as the kernel reports it
# ---------------------------------------------------------------------------


def _kernel(status: int, maxerror: int, result: int = 0) -> Any:
    def adjtimex(timex: Any) -> int:
        timex._obj.status = status
        timex._obj.maxerror = maxerror
        return result

    libc = mock.MagicMock()
    libc.adjtimex.side_effect = adjtimex
    return mock.patch.object(ctypes, 'CDLL', return_value=libc)


@pytest.mark.parametrize(
    ('status', 'maxerror', 'result', 'synced'),
    [
        (0x2001, 50_000, 0, True),
        # STA_UNSYNC: no NTP client has disciplined the clock.
        (0x0040, 50_000, 5, False),
        # Synced once, but too long ago to trust.
        (0x2001, 16_000_000, 0, False),
        # adjtimex itself failed.
        (0, 0, -1, False),
    ],
)
def test_network_time_comes_from_the_kernel(
    status: int, maxerror: int, result: int, synced: bool
) -> None:
    with _kernel(status, maxerror, result):
        assert display_clock.network_time_synced() is synced


def test_no_adjtimex_means_no_network_time() -> None:
    with mock.patch.object(ctypes, 'CDLL', side_effect=OSError('no libc')):
        assert display_clock.network_time_synced() is False


def test_the_query_changes_nothing() -> None:
    """``modes`` 0 makes ``adjtimex`` a read; anything else would try
    to change the clock."""
    seen: list[int] = []

    def adjtimex(timex: Any) -> int:
        seen.append(timex._obj.modes)
        return 0

    libc = mock.MagicMock()
    libc.adjtimex.side_effect = adjtimex
    with mock.patch.object(ctypes, 'CDLL', return_value=libc):
        display_clock.network_time_synced()
    assert seen == [0]


# ---------------------------------------------------------------------------
# The viewer's loop
# ---------------------------------------------------------------------------


@pytest.fixture
def viewer() -> Any:
    import anthias_viewer

    return anthias_viewer


@pytest.mark.parametrize(
    ('backend', 'enabled', 'checked'),
    [
        ('nec', True, True),
        ('nec', False, False),
        ('cec', True, False),
        ('samsung', True, False),
    ],
)
def test_the_viewer_checks_only_a_sharp_nec_display_with_sync_on(
    viewer: Any, backend: str, enabled: bool, checked: bool
) -> None:
    active = mock.MagicMock()
    active.name = backend
    outcome = {'status': 'waiting'}
    with (
        mock.patch.dict(settings, {'nec_clock_sync': enabled}),
        mock.patch.object(display_backend, 'active', return_value=active),
        mock.patch.object(display_clock, 'sync', return_value=outcome) as sync,
    ):
        delay = viewer._display_clock_tick()
    assert sync.called is checked
    expected = display_clock.RETRY_S if checked else display_clock.INTERVAL_S
    assert delay == expected


def test_a_wake_cuts_the_wait_short_and_cancels(viewer: Any) -> None:
    """The viewer sleeps on its wake event, so turning the switch off
    (or a new selection) during the wait cancels the correction."""
    active = mock.MagicMock()
    active.name = 'nec'
    seen: dict[str, Any] = {}

    def sync(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {'status': 'in_step'}

    with (
        mock.patch.dict(settings, {'nec_clock_sync': True}),
        mock.patch.object(display_backend, 'active', return_value=active),
        mock.patch.object(viewer, '_display_clock_wake') as wake,
        mock.patch.object(display_clock, 'sync', side_effect=sync),
    ):
        viewer._display_clock_tick()
        assert seen['sleep'] == wake.wait
        wake.is_set.return_value = False
        assert seen['still_due']() is True
        wake.is_set.return_value = True
        assert seen['still_due']() is False


def test_a_wake_during_a_check_is_not_lost(viewer: Any) -> None:
    wake = threading.Event()

    def tick() -> float:
        # The switch is turned off while this check runs.
        wake.set()
        return display_clock.INTERVAL_S

    with (
        mock.patch.object(viewer, '_display_clock_wake', wake),
        mock.patch.object(viewer, '_display_clock_tick', side_effect=tick),
    ):
        started = time.monotonic()
        viewer._display_clock_step()
    # The wait returned at once instead of sleeping an hour.
    assert time.monotonic() - started < 5
    assert wake.is_set()


def test_the_viewer_waits_for_a_backend_selection(viewer: Any) -> None:
    active = mock.MagicMock()
    active.name = 'nec'
    with (
        mock.patch.dict(settings, {'nec_clock_sync': True}),
        mock.patch.object(display_backend, 'active', return_value=active),
        mock.patch.object(viewer, '_display_backend_selecting') as selecting,
        mock.patch.object(display_clock, 'sync') as sync,
    ):
        selecting.is_set.return_value = True
        viewer._display_clock_tick()
    sync.assert_not_called()


def test_a_failing_check_never_stops_the_loop(viewer: Any) -> None:
    active = mock.MagicMock()
    active.name = 'nec'
    with (
        mock.patch.dict(settings, {'nec_clock_sync': True}),
        mock.patch.object(display_backend, 'active', return_value=active),
        mock.patch.object(
            display_clock, 'sync', side_effect=RuntimeError('bug')
        ),
    ):
        assert viewer._display_clock_tick() == display_clock.INTERVAL_S


def test_turning_sync_on_checks_right_away(viewer: Any) -> None:
    with (
        mock.patch.object(viewer, '_display_clock_enabled', False),
        mock.patch.object(viewer, '_display_clock_wake') as wake,
        mock.patch.dict(settings, {'nec_clock_sync': True}),
    ):
        viewer._maybe_wake_display_clock()
    wake.set.assert_called_once()


def test_other_reloads_leave_the_display_alone(viewer: Any) -> None:
    with (
        mock.patch.object(viewer, '_display_clock_enabled', True),
        mock.patch.object(viewer, '_display_clock_wake') as wake,
        mock.patch.dict(settings, {'nec_clock_sync': True}),
    ):
        viewer._maybe_wake_display_clock()
    wake.set.assert_not_called()
