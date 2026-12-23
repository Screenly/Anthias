"""Keep a Sharp/NEC display's clock in step with the player's.

Anthias never reads the display's clock, but the display's own
schedules, timers and holidays run on it, and nothing else sets it: a
display that lost power for long enough, or was never set, keeps the
wrong time indefinitely. The viewer runs :func:`sync` at startup and
then about hourly (``INTERVAL_S``), which also follows a daylight
saving change within the hour.

Rules:

* Only from a trusted clock. A Raspberry Pi has no battery-backed
  clock, so until network time has synced its time can be days off;
  copying that onto the display would make things worse. Until the
  kernel reports the clock synchronized (:func:`network_time_synced`,
  the same check as ``timedatectl``'s "System clock synchronized")
  nothing is read or written, and the viewer tries again in a minute.
* Read first, and write only when the display is more than
  ``THRESHOLD_S`` off, so a display in step sees no writes. The
  protocol carries minutes, not seconds, so the comparison is made to
  the minute and a write lands on a minute boundary.
* Local time in Anthias' time zone (Settings → Time zone), summer time
  included: the display stores a wall-clock time and no time zone.
* A display that does not support the clock commands is logged once
  and recorded, never reported as a failure.

The last outcome is kept in Redis (``STATE_KEY``) for System Info.
"""

import ctypes
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from anthias_server.lib import necpd

logger = logging.getLogger(__name__)

#: How far off the display may be before it is set.
THRESHOLD_S = 60

#: How often a display in step is checked again.
INTERVAL_S = 3600

#: How soon to try again when the check could not run yet (no network
#: time, or another display command held the line).
RETRY_S = 60

#: Redis key with the last outcome, for System Info.
STATE_KEY = 'display_clock_sync'


class Status(StrEnum):
    IN_STEP = 'in_step'
    CORRECTED = 'corrected'
    CANCELLED = 'cancelled'
    WAITING = 'waiting'
    UNSUPPORTED = 'unsupported'
    FAILED = 'failed'


#: ``STA_UNSYNC`` in ``struct timex.status`` (``<sys/timex.h>``).
_STA_UNSYNC = 0x0040

#: The largest ``maxerror`` (microseconds) still counted as synced:
#: systemd's ``ntp_synced()``, behind ``timedatectl``.
_MAX_ERROR_US = 16_000_000


class _Timex(ctypes.Structure):
    """``struct timex`` from ``<sys/timex.h>``, up to ``status``.

    The fields after it are covered by ``_rest`` with room to spare:
    the kernel writes the whole structure and this module only reads
    the fields named here.
    """

    _fields_ = (
        ('modes', ctypes.c_uint),
        ('offset', ctypes.c_long),
        ('freq', ctypes.c_long),
        ('maxerror', ctypes.c_long),
        ('esterror', ctypes.c_long),
        ('status', ctypes.c_int),
        ('_rest', ctypes.c_byte * 256),
    )


def network_time_synced() -> bool:
    """Whether the kernel's clock is synchronized to network time.

    ``adjtimex()`` with no changes requested only reads, needs no
    privilege, and answers the same inside a container as on the host.
    Every NTP client in use (systemd-timesyncd, chrony, ntpd) keeps
    these flags up to date.
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        timex = _Timex()
        if libc.adjtimex(ctypes.byref(timex)) < 0:
            return False
    except (OSError, AttributeError):
        logger.warning('Could not ask the kernel whether time is synced')
        return False
    return not timex.status & _STA_UNSYNC and timex.maxerror < _MAX_ERROR_US


def _zone() -> ZoneInfo:
    from anthias_server.django_project.settings import resolve_time_zone

    return ZoneInfo(resolve_time_zone())


def _utc_now() -> datetime:
    return datetime.now(UTC)


def drift_seconds(shown: datetime, now: datetime) -> int:
    """How far the display's clock (``shown``, naive wall-clock time to
    the minute) is ahead of ``now`` (aware, in the display's time
    zone), compared to the minute. Negative when it is behind.

    The display truncates to the minute, so one in step reads either
    this minute or, right at its turn, the last one: at most 60
    seconds either way, never past ``THRESHOLD_S``.
    """
    wall = now.replace(tzinfo=None, second=0, microsecond=0)
    return int((shown - wall).total_seconds())


def _until_next_minute(now: datetime) -> float:
    return 60 - now.second - now.microsecond / 1_000_000


#: Whether "not supported" has been logged since the viewer started.
_unsupported_logged = False


def _publish(state: dict[str, Any]) -> None:
    from anthias_common.utils import connect_to_redis

    try:
        connect_to_redis().set(STATE_KEY, json.dumps(state))
    except Exception:
        logger.warning('Could not record the display clock check')


def _previous() -> dict[str, Any]:
    from anthias_common.utils import connect_to_redis

    try:
        raw = connect_to_redis().get(STATE_KEY)
        state = json.loads(raw) if raw else {}
    except Exception:
        return {}
    return state if isinstance(state, dict) else {}


def _record(status: Status, now: datetime, **fields: Any) -> dict[str, Any]:
    """Publish an outcome, keeping when the clock was last set."""
    state: dict[str, Any] = {
        'status': str(status),
        'checked_at': now.astimezone(UTC).isoformat(),
        **fields,
    }
    corrected_at = _previous().get('corrected_at')
    if status == Status.CORRECTED:
        corrected_at = state['checked_at']
    if corrected_at:
        state['corrected_at'] = corrected_at
    _publish(state)
    return state


def _unsupported(now: datetime, exc: BaseException) -> dict[str, Any]:
    global _unsupported_logged
    if not _unsupported_logged:
        logger.info(
            'This Sharp/NEC display has no clock Anthias can set (%s); '
            'not syncing it',
            exc,
        )
        _unsupported_logged = True
    return _record(Status.UNSUPPORTED, now)


def _failed(
    action: str, now: datetime, exc: BaseException, **fields: Any
) -> dict[str, Any]:
    if necpd.is_not_supported(exc):
        return _unsupported(now, exc)
    logger.warning('Could not %s the Sharp/NEC display clock: %s', action, exc)
    # Another command on the line is no fault: try again shortly.
    retry = isinstance(exc, necpd.NecBusyError)
    return _record(Status.FAILED, now, error=str(exc), retry=retry, **fields)


def sync(
    *,
    clock: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], Any] = time.sleep,
    still_due: Callable[[], bool] = lambda: True,
) -> dict[str, Any]:
    """Check the display's clock once, and set it when it is off.

    Returns the outcome it published: ``status`` (a :class:`Status`),
    ``checked_at``, and with a reading ``display`` (what the display
    showed) and ``drift_s``. ``clock`` and ``sleep`` are for tests.

    ``still_due`` is asked after the wait for the minute boundary: when
    it says no (the switch was turned off, or another display or
    connection was chosen meanwhile), nothing is written and the
    outcome is ``cancelled``, which is not published.
    """
    if not network_time_synced():
        logger.debug('Display clock: waiting for network time')
        return _record(Status.WAITING, clock())
    zone = _zone()
    try:
        # Read and write the same display, even if a new one is chosen
        # while the correction waits for the minute to turn.
        at = necpd.line()
        shown = necpd.read_clock(at)
    except necpd.errors() as exc:
        return _failed('read', clock(), exc)
    now = clock().astimezone(zone)
    drift = drift_seconds(shown, now)
    reading = {'display': shown.isoformat(), 'drift_s': drift}
    if abs(drift) <= THRESHOLD_S:
        return _record(Status.IN_STEP, now, **reading)
    # Land the write on a minute boundary: the display keeps no
    # seconds, so setting 10:05 at 10:05:50 would leave it 50 s slow.
    sleep(_until_next_minute(now))
    if not still_due() or not network_time_synced():
        logger.info('Display clock correction cancelled: settings changed')
        return {'status': str(Status.CANCELLED), **reading}
    target = clock().astimezone(zone)
    try:
        echoed = necpd.write_clock(target, at)
    except necpd.errors() as exc:
        return _failed('set', target, exc, **reading)
    logger.info(
        'Set the Sharp/NEC display clock from %s to %s (%s, %s)',
        shown.strftime('%Y-%m-%d %H:%M'),
        echoed.strftime('%Y-%m-%d %H:%M'),
        describe_drift(drift),
        target.tzname(),
    )
    return _record(
        Status.CORRECTED, target, set_to=echoed.isoformat(), **reading
    )


def next_delay(outcome: dict[str, Any]) -> float:
    """Seconds until the next check after ``outcome``."""
    if outcome.get('status') == Status.CANCELLED:
        # Whatever cancelled it asked for a fresh look.
        return 0
    if outcome.get('status') == Status.WAITING:
        return RETRY_S
    if outcome.get('retry'):
        return RETRY_S
    return INTERVAL_S


def describe_drift(seconds: int) -> str:
    """``seconds`` off in words: "11 h 36 min behind", "3 min ahead"."""
    minutes = abs(seconds) // 60
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [
        f'{value} {unit}'
        for value, unit in ((days, 'd'), (hours, 'h'), (minutes, 'min'))
        if value
    ]
    if not parts:
        return 'less than a minute off'
    return f'{" ".join(parts)} {"ahead" if seconds > 0 else "behind"}'


def last() -> dict[str, Any]:
    """The last published outcome, or an empty dict."""
    return _previous()
