"""Sharp/NEC large-format displays, over NEC's external control protocol.

Sharp/NEC displays with a Raspberry Pi Compute Module slot (CM3 in the
P/V xx4 series, CM4 in the M/MA/ME/P xx1/xx5 series) wire the module's
GPIO 14/15 UART to the display's control input. Over it the display
reports its power state, model, serial number, firmware, temperature
sensors, fans, self-diagnosis codes and operating hours, and takes
power and every other setting. The same protocol runs on the display's
RS-232C port and its LAN control port (TCP 7142), so a display that is
not hosting the Pi can be driven too.

The protocol lives in Rust (``Screenly-Labs/necpd``, exposed as
``anthias_native.necpd``); this module is the Anthias side of it: which
display to talk to, the lock that keeps two commands off the wire at
once, power requests taking priority over a diagnostics snapshot (they
cancel it before its next command), and the translation into the ``PowerStatus`` vocabulary the CEC
backend already uses. Like CEC, it runs in the viewer, the one
container that can open the UART on every deployment (see
``cec_client``).

Configuration (``anthias.conf``, ``[main]``):

* ``display_control`` — ``auto`` (default), ``cec`` or ``nec``. See
  ``display_backend``.
* ``nec_display_target`` — empty to find the Compute Module's UART
  from the device tree, or a serial device (``/dev/ttyUSB0``) or a LAN
  address (``tcp://192.0.2.10``, port 7142 by default).
* ``nec_monitor_id`` — the display's Monitor ID: 1-100 (default 1),
  ``all``, or a group letter ``A``-``J``.
"""

import logging
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import ModuleType
from typing import Any

from anthias_server.lib.cec import PowerStatus

logger = logging.getLogger(__name__)

#: Reply timeout per command. A display answers in tens of
#: milliseconds; the SDK's 7s is for slow LAN links. Every command is
#: retried once (as the SDK does), so a silent display costs about
#: twice this plus the one-second retry pause.
TIMEOUT_MS = 2000

#: Longest a whole operation can take on a display that never answers:
#: lock wait, then the first command's two attempts and retry pause.
#: ``diagnostics`` stops at the first timeout, so it shares the bound.
MAX_OPERATION_S = 2 * TIMEOUT_MS / 1000 + 1 + 5

_LOCK_WAIT_S = 5

#: ``necpd::diagnostics::SNAPSHOT_TIMEOUT``: how long a snapshot may
#: run once the transport is open. ``cec_client.DIAGNOSTICS_TIMEOUT_MS``
#: must cover it plus ``_LOCK_WAIT_S``.
SNAPSHOT_TIMEOUT_S = 45

_lock = threading.Lock()

#: Cancel tokens of every diagnostics snapshot running or waiting for
#: the wire. Guarded by ``_snapshot_lock``, never by ``_lock``, so a
#: power request can reach them while a snapshot holds the wire. A set,
#: not one slot: a second snapshot registering must not hide the first,
#: which may be the one holding the wire.
_snapshot_cancels: set[Any] = set()
_snapshot_lock = threading.Lock()

#: Why the last ``probe()`` got no answer, for the connection test in
#: Settings (``display_errors.failure()``).
probe_error: dict[str, str] = {}


class NecBusyError(Exception):
    """Another command was on the wire; nothing was sent."""


class NecUnavailableError(Exception):
    """No display target is configured or detected."""


class NecConfigurationError(Exception):
    """Invalid Sharp/NEC configuration."""


class NecPreemptedError(Exception):
    """A power request cancelled the diagnostics snapshot."""


def _native() -> ModuleType:
    # Imported lazily so this module (and the server, which imports it
    # for its constants) loads without the extension.
    from anthias_native import necpd as native

    return native


def errors() -> tuple[type[BaseException], ...]:
    """Exceptions a display operation can raise.

    Built without importing the extension: callers evaluate this in an
    ``except`` clause, so an extension that fails to load must surface
    as an ordinary, handled ``ImportError`` (or a loader ``OSError``)
    rather than escape from the handler and leave the caller waiting.
    The native ``NecError`` is only included once the extension is
    loaded, which is the only way one can have been raised.
    """
    base: tuple[type[BaseException], ...] = (
        OSError,
        ImportError,
        NecUnavailableError,
        NecBusyError,
        NecConfigurationError,
        NecPreemptedError,
    )
    native_error = getattr(
        sys.modules.get('anthias_native.necpd'), 'NecError', None
    )
    if isinstance(native_error, type) and issubclass(
        native_error, BaseException
    ):
        return (*base, native_error)
    return base


@contextmanager
def _exclusive() -> Iterator[None]:
    if not _lock.acquire(timeout=_LOCK_WAIT_S):
        raise NecBusyError('another display command is in progress')
    try:
        yield
    finally:
        _lock.release()


def detect() -> dict[str, Any]:
    """The Compute Module and the UART wired to the display, if any.

    Keys: ``model``, ``compute_module`` (``'CM3'``, ``'CM4'``, ... or
    ``None``), ``serial_port``, ``method`` and ``warnings`` (boot
    configuration problems, e.g. a kernel console on the UART).
    """
    return dict(_native().detect())


def _settings() -> Any:
    from anthias_server.settings import settings

    return settings


def target() -> str | None:
    """Where the display is: the configured target or the detected UART."""
    configured = str(_settings()['nec_display_target'] or '').strip()
    if configured:
        return configured
    found = detect()
    if not found.get('compute_module'):
        return None
    port = found.get('serial_port')
    return str(port) if port else None


def _monitor_id() -> str:
    return str(_settings()['nec_monitor_id'] or '1').strip() or '1'


def monitor_id() -> str:
    """The configured Monitor ID (``nec_monitor_id``), for reports."""
    return _monitor_id()


def _run[T](fn: Callable[[str, str], T]) -> T:
    where = target()
    if not where:
        raise NecUnavailableError('no Sharp/NEC display target')
    with _exclusive():
        try:
            return fn(where, _monitor_id())
        except ValueError as exc:
            raise NecConfigurationError(
                f'invalid Sharp/NEC configuration: {exc}'
            ) from exc


def probe() -> bool:
    """Whether a Sharp/NEC display answers at the target.

    Asks for the power state, which every model supports. Used once at
    viewer start to pick the backend, so it must not raise.
    """
    global probe_error
    probe_error = {}
    try:
        _run(
            lambda where, mid: _native().power_status(
                where, monitor_id=mid, timeout_ms=TIMEOUT_MS
            )
        )
    except Exception as exc:
        from anthias_server.lib import display_errors, display_telemetry

        logger.info('No Sharp/NEC display answered: %s', exc)
        # A silent or absent display is the normal answer on most
        # devices (a breadcrumb); a port that will not open, a garbled
        # reply or a missing extension is reported.
        display_telemetry.report(exc, operation='probe', backend='nec')
        probe_error = display_errors.failure('nec', exc)
        return False
    return True


def _preempt_diagnostics() -> None:
    """Stop a running diagnostics snapshot before its next command.

    Power requests come from people and schedules and must not wait out
    a health poll that can take far longer than ``_LOCK_WAIT_S``. The
    snapshot finishes the command already on the wire and then lets go
    of the lock, within about one command round-trip.
    """
    with _snapshot_lock:
        for token in _snapshot_cancels:
            token.cancel()


def power_status() -> PowerStatus:
    """The display's power state."""
    from anthias_native import necpd as native

    _preempt_diagnostics()
    raw = _run(
        lambda where, mid: native.display_power_status(
            where, monitor_id=mid, timeout_ms=TIMEOUT_MS
        )
    )
    return PowerStatus(raw)


def set_power(on: bool) -> tuple[int, int]:
    """Turn the display on or off (standby).

    Returns ``(acknowledged, attempted)`` like ``cec.set_power``: one
    display, acknowledged when it echoed the command.
    """
    from anthias_native import necpd as native

    _preempt_diagnostics()
    return _run(
        lambda where, mid: native.display_set_power(
            where, on, monitor_id=mid, timeout_ms=TIMEOUT_MS
        )
    )


#: Audio / Audio Volume, 0 to the maximum the display reports (100).
VOLUME_OPCODE = 0x0062
#: Audio / Mute: 1 is mute, 2 unmute (0 also unmutes, set only).
MUTE_OPCODE = 0x008D
_MUTED = 1
_UNMUTED = 2


def _read(
    native: ModuleType, where: str, mid: str, opcode: int, what: str
) -> Any:
    """Read ``opcode``. A display without it answers with a result
    code rather than an error reply; raise that as one, like a write."""
    current = native.get_parameter(
        where, opcode, monitor_id=mid, timeout_ms=TIMEOUT_MS
    )
    if current['result'] != 0:
        raise native.NecNotSupportedError(
            f'the display does not support {what} ({opcode:#06x})'
        )
    return current


def step_volume(up: bool) -> tuple[int, int]:
    """Turn the volume up or down one step, like the remote's keys.

    Reads the level and writes it back one higher or lower, clamped
    to what the display allows, under one hold of the wire so nothing
    else lands in between. Returns ``(acknowledged, attempted)`` like
    ``cec.press_key``: one display, acknowledged when it took the
    write.
    """
    native = _native()

    def step(where: str, mid: str) -> tuple[int, int]:
        current = _read(native, where, mid, VOLUME_OPCODE, 'volume')
        level = int(current['current_value'])
        highest = int(current['max_value'])
        wanted = min(level + 1, highest) if up else max(level - 1, 0)
        native.set_parameter(
            where,
            VOLUME_OPCODE,
            wanted,
            monitor_id=mid,
            timeout_ms=TIMEOUT_MS,
        )
        logger.info('Sharp/NEC volume %d -> %d', level, wanted)
        return 1, 1

    _preempt_diagnostics()
    return _run(step)


def toggle_mute() -> tuple[int, int]:
    """Mute the display's audio, or unmute it when it is muted.

    A toggle, like the remote's mute key and CEC's. Returns
    ``(acknowledged, attempted)`` like :func:`step_volume`.
    """
    native = _native()

    def toggle(where: str, mid: str) -> tuple[int, int]:
        current = _read(native, where, mid, MUTE_OPCODE, 'audio mute')
        muted = int(current['current_value']) == _MUTED
        native.set_parameter(
            where,
            MUTE_OPCODE,
            _UNMUTED if muted else _MUTED,
            monitor_id=mid,
            timeout_ms=TIMEOUT_MS,
        )
        logger.info('Sharp/NEC audio %s', 'unmuted' if muted else 'muted')
        return 1, 1

    _preempt_diagnostics()
    return _run(toggle)


def diagnostics() -> dict[str, Any]:
    """Everything the display reports about itself, plus detection.

    See ``necpd::diagnostics`` for the fields. A field the
    display does not support is reported with an ``error`` rather than
    failing the whole snapshot. Raises ``NecPreemptedError`` when a
    power request cancelled it (``_preempt_diagnostics``); the token is
    registered before the wire lock is taken, so a power request that
    arrives while the snapshot is still waiting for the lock cancels it
    too, before anything is sent.
    """
    native = _native()
    token = native.CancelToken()
    with _snapshot_lock:
        _snapshot_cancels.add(token)
    try:
        snapshot = _run(
            lambda where, mid: native.diagnostics(
                where, monitor_id=mid, timeout_ms=TIMEOUT_MS, cancel=token
            )
        )
    except native.NecCancelledError as exc:
        raise NecPreemptedError(
            'diagnostics cancelled for a power request'
        ) from exc
    finally:
        with _snapshot_lock:
            _snapshot_cancels.discard(token)
    from anthias_server.lib import display_telemetry

    result = dict(snapshot)
    display_telemetry.record_identity(result)
    if 'incomplete' in result:
        display_telemetry.report_incomplete_snapshot(str(result['incomplete']))
    result['detection'] = detect()
    return result


def main(argv: list[str] | None = None) -> int:
    """``python -m anthias_server.lib.necpd detect|status|on|off|diagnostics``

    For checking a display by hand inside the viewer container, with the
    same settings the viewer uses.
    """
    import json
    import sys

    args = sys.argv[1:] if argv is None else argv
    command = args[0] if args else 'diagnostics'
    if command == 'detect':
        result: Any = detect()
    elif command == 'status':
        result = str(power_status())
    elif command in ('on', 'off'):
        result = set_power(command == 'on')
    elif command == 'diagnostics':
        result = diagnostics()
    else:
        print(main.__doc__, file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
