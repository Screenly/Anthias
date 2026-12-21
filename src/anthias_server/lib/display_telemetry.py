"""Sentry reporting for display control (HDMI-CEC, Sharp/NEC, Samsung, LG).

Display control runs on hardware the team cannot reach, so Sentry is
the only view of what goes wrong in the field. The viewer turns every
display failure into a reply (the server must get an answer), so
without this module none of them would ever be reported. Rules:

* **Unexpected failures are events**, with the stack trace and the
  tags below: a port or socket that will not open or breaks mid-command
  (``NecTransportError``, whose ``__cause__`` is the ``OSError``), a
  malformed or mismatched reply (``NecProtocolError``), a panic in the
  native code (``NecPanicError``), the same failures from the Samsung
  and LG bindings (``Samsung*Error``, ``Lg*Error``), the extension failing to load
  (``ImportError``/``OSError``), a CEC adapter ioctl failing, backend
  selection failing, and a diagnostics snapshot that stopped early.
* **Expected states are breadcrumbs**: an unsupported command, a
  display that did not answer in time, a busy wire or bus, a snapshot
  preempted by a power request, no display configured. They ride along
  on the next real event instead of being one.
* **One bad display must not flood Sentry.** The diagnostics poll runs
  every five minutes, so each distinct failure (backend, operation,
  exception type, command) is sent at most once per
  ``REPORT_INTERVAL_S`` per process. Repeats in between become
  breadcrumbs, and the next event carries how many were held back.
  ``settings._sentry_before_send`` thins what gets through further
  (powers of two per day, per device).

Every event carries ``display_backend``, ``compute_module``
(``true``/``false``), ``cm_generation`` (``cm3``, ``cm4``, ... or
``none``), ``necpd_version``, ``display_operation``, and when known the
command in flight (``display_command``), ``nec_monitor_id``,
``nec_target`` (a serial path as is; a LAN host replaced by
``<redacted>``), ``display_model``, ``display_firmware``, and the
latest snapshot's ``display_temp_status`` / ``display_fan_status``
(``ok``/``warn``/``fail``, by ``display_stats.health_levels``).

The same calls also keep the daily GA4 figures
(``anthias_common.display_stats``): what was selected, the model and
firmware, and counters for snapshots, power commands and errors by
category. ``lib.telemetry`` sends them once a day.
"""

import errno
import logging
import re
import sys
import threading
import time
from typing import Any

import sentry_sdk

from anthias_common import display_stats

logger = logging.getLogger(__name__)

#: Minimum time between two events for the same failure, per process.
REPORT_INTERVAL_S = 3600.0

#: Distinct failures remembered for rate limiting; the oldest go first.
_MAX_KEYS = 256

#: CEC ioctl errnos that describe the HDMI link rather than a fault:
#: no physical address (nothing plugged in, or the sink is off at the
#: mains) and the adapter busy with another transmit.
_EXPECTED_CEC_ERRNOS = frozenset({errno.ENONET, errno.EBUSY})

#: Rate-limit clock; monotonic, so a clock step cannot reset windows.
_clock = time.monotonic

#: Backend names reported as they are; anything else is ``other``.
_BACKENDS = ('cec', 'nec', 'samsung', 'lg', 'none')

#: The native modules whose typed exceptions are classified here, with
#: the prefix their exception names carry.
_NATIVE_MODULES = (
    ('anthias_native.necpd', 'Nec'),
    ('anthias_native.samsung', 'Samsung'),
    ('anthias_native.lg', 'Lg'),
)


def native_types(*suffixes: str) -> tuple[type[BaseException], ...]:
    """The loaded native exception classes named ``<prefix><suffix>``,
    across every display binding. Read from ``sys.modules`` only, so a
    binding that failed to load is skipped rather than imported."""
    found: list[type[BaseException]] = []
    for module_name, prefix in _NATIVE_MODULES:
        module = sys.modules.get(module_name)
        for suffix in suffixes:
            cls = getattr(module, f'{prefix}{suffix}', None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                found.append(cls)
    return tuple(found)


_lock = threading.Lock()
_last_sent: dict[tuple[str, ...], tuple[float, int]] = {}
_selection: dict[str, str] = {}
_identity: dict[str, str] = {}


def redact_target(target: str | None, default_port: str = '7142') -> str:
    """A display target safe to send: port names (``/dev/ttyUSB0``) as they
    are, any other path and a LAN
    host replaced by ``<redacted>`` (the port is kept; ``default_port``
    when none is given, 7142 for Sharp/NEC)."""
    if not target:
        return 'none'
    target = target.strip()
    if target.startswith('/'):
        # /dev/serial/by-id/... carries the adapter's serial number.
        if re.fullmatch(r'/dev/tty[A-Z]+\d+', target):
            return target
        return '/dev/<redacted>'
    # A PIN (tcp://PIN@host) is dropped with the host.
    match = re.fullmatch(
        r'(?:tcp://)?(?:[^@/]*@)?(?:\[[^\]]*\]|[^:/@]*)(?::(\d+))?/?',
        target,
    )
    if match is None:
        return '<redacted>'
    port = match.group(1) or default_port
    return f'tcp://<redacted>:{port}'


def necpd_version() -> str:
    """The necpd crate version, if the extension is loaded.

    Read from ``sys.modules`` only: this runs while reporting a failure,
    possibly the extension failing to load, so it must not import it.
    """
    native = sys.modules.get('anthias_native.necpd')
    version = getattr(native, 'NECPD_VERSION', None)
    return str(version) if version else 'not-loaded'


def record_selection(summary: dict[str, Any]) -> None:
    """Remember the backend the viewer picked, and tag every later event
    from this process with it (not just display ones). Never raises."""
    try:
        _record_selection(summary)
        _stats(display_stats.set_selection, _selection_info(summary))
    except Exception:
        logger.debug('Could not record the display selection', exc_info=True)


def _selection_info(summary: dict[str, Any]) -> dict[str, str]:
    """The GA4 fields for a selection summary (low cardinality, no
    path, address or monitor ID)."""
    backend = str(summary.get('backend') or 'none')
    mode = str(summary.get('mode') or '')
    return {
        'display_backend': backend if backend in _BACKENDS else 'other',
        'display_mode': 'auto'
        if mode == 'auto'
        else 'forced'
        if mode in _BACKENDS
        else 'unknown',
        'cm_generation': display_stats.cm_generation(
            summary.get('compute_module')
        ),
        'display_transport': display_stats.transport(summary.get('nec_target'))
        if backend == 'nec'
        else 'none',
        'display_detection': str(summary.get('detection') or 'unknown'),
        'necpd_version': display_stats.normalize_version(
            summary.get('necpd_version') or necpd_version()
        ),
    }


def _stats(fn: Any, *args: Any) -> None:
    """Run a ``display_stats`` writer against Redis. Never raises:
    telemetry must not get in the way of display control."""
    try:
        from anthias_common.utils import connect_to_redis

        fn(connect_to_redis(), *args)
    except Exception:
        logger.debug('Could not update display stats', exc_info=True)


def record_snapshot(
    outcome: str, report: dict[str, Any] | None = None
) -> None:
    """Count a diagnostics snapshot (``display_stats.SNAP_*``) and keep
    the worst temperature and fan level it showed. Never raises."""
    _stats(display_stats.record, outcome)
    if not report:
        return
    try:
        levels = display_stats.health_levels(report)
    except Exception:
        logger.debug('Could not read display health levels', exc_info=True)
        return
    for field, level in levels.items():
        _stats(display_stats.record_worst, field, level)


def record_power(ok: bool) -> None:
    """Count a power command that reached the display or failed."""
    _stats(
        display_stats.record,
        display_stats.POWER_OK if ok else display_stats.POWER_FAILED,
    )


def error_category(exc: BaseException) -> str | None:
    """``display_stats.ERR_*`` for a failure, or ``None`` for one that
    is not a display error (preempted, cancelled, no display)."""
    from anthias_server.lib import cec, necpd, vendor_display

    def is_native(*suffixes: str) -> bool:
        types = native_types(*suffixes)
        return bool(types) and isinstance(exc, types)

    if isinstance(
        exc,
        cec.CecBusyError
        | necpd.NecBusyError
        | vendor_display.DisplayBusyError,
    ) or (isinstance(exc, OSError) and exc.errno == errno.EBUSY):
        return display_stats.ERR_BUSY
    if is_native('NotSupportedError'):
        return display_stats.ERR_UNSUPPORTED
    if is_native('ProtocolError', 'PanicError'):
        return display_stats.ERR_PROTOCOL
    if isinstance(exc, OSError) and exc.errno == errno.ENONET:
        # No physical address: nothing plugged in, or off at the mains.
        return None
    if is_native('TransportError', 'TimeoutError') or isinstance(exc, OSError):
        return display_stats.ERR_TRANSPORT
    return None


def _record_selection(summary: dict[str, Any]) -> None:
    compute_module = str(summary.get('compute_module') or '')
    tags = {
        'display_backend': str(summary.get('backend') or 'none'),
        'compute_module': 'true' if compute_module else 'false',
        'cm_generation': compute_module.lower() or 'none',
    }
    with _lock:
        _selection.clear()
        _selection.update(tags)
        if summary.get('backend') == 'nec':
            _selection['nec_target'] = redact_target(summary.get('nec_target'))
            _selection['nec_monitor_id'] = str(
                summary.get('nec_monitor_id') or '1'
            )
        elif summary.get('backend') in ('samsung', 'lg'):
            _selection['vendor_target'] = str(
                summary.get('vendor_target') or 'none'
            )
    scope = sentry_sdk.get_global_scope()
    for key, value in tags.items():
        scope.set_tag(key, value)


def record_identity(report: dict[str, Any]) -> None:
    """Remember the model and firmware a Sharp/NEC snapshot reported.
    Never raises."""
    try:
        _record_identity(report)
    except Exception:
        logger.debug('Could not record the display identity', exc_info=True)


def _record_identity(report: dict[str, Any]) -> None:
    identity: dict[str, str] = {}
    model = report.get('model')
    if isinstance(model, str) and model:
        identity['display_model'] = model
    firmware = report.get('firmware')
    if isinstance(firmware, list):
        versions = [str(v) for v in firmware if isinstance(v, str) and v]
        if versions:
            identity['display_firmware'] = ','.join(versions)
    with _lock:
        _identity.update(identity)
        # The latest snapshot's health, by the same rule as the System
        # Info card and the GA4 bucket (display_stats.health_levels).
        _identity.pop('display_temp_status', None)
        _identity.pop('display_fan_status', None)
        levels = display_stats.health_levels(report)
        if display_stats.TEMP_WORST in levels:
            _identity['display_temp_status'] = levels[display_stats.TEMP_WORST]
        if display_stats.FAN_WORST in levels:
            _identity['display_fan_status'] = levels[display_stats.FAN_WORST]
    if identity:
        _stats(
            display_stats.set_identity,
            report.get('model'),
            report.get('firmware'),
        )


def _monitor_id() -> str | None:
    try:
        from anthias_server.lib import necpd

        return necpd.monitor_id()
    except Exception:
        return None


def context(
    operation: str,
    *,
    backend: str | None = None,
    exc: BaseException | None = None,
) -> dict[str, str]:
    """The tags for a display event (see the module docstring)."""
    with _lock:
        tags = dict(_selection)
        tags.update(_identity)
    tags.setdefault('compute_module', 'false')
    tags.setdefault('cm_generation', 'none')
    tags['display_backend'] = (
        backend or tags.get('display_backend') or 'unknown'
    )
    tags['display_operation'] = operation
    tags['necpd_version'] = necpd_version()
    if tags['display_backend'] == 'samsung':
        from anthias_server.lib import samsung

        tags['samsung_rs_version'] = samsung.version()
    if tags['display_backend'] == 'nec' and 'nec_monitor_id' not in tags:
        monitor_id = _monitor_id()
        if monitor_id:
            tags['nec_monitor_id'] = monitor_id
    command = getattr(exc, 'command', None)
    if isinstance(command, str) and command:
        tags['display_command'] = command
    return tags


def is_expected(exc: BaseException) -> bool:
    """Whether ``exc`` is a normal display state rather than a fault."""
    from anthias_server.lib import (
        cec,
        display_backend,
        necpd,
        vendor_display,
    )

    if isinstance(
        exc,
        (
            # Selection failing was reported once, when it happened.
            display_backend.DisplayUnavailableError,
            cec.CecBusyError,
            necpd.NecBusyError,
            necpd.NecPreemptedError,
            necpd.NecUnavailableError,
            necpd.NecConfigurationError,
            vendor_display.DisplayBusyError,
            vendor_display.DisplayNotConfiguredError,
            vendor_display.DisplayConfigurationError,
            TimeoutError,
        ),
    ):
        return True
    expected_native = native_types(
        'TimeoutError', 'NotSupportedError', 'CancelledError'
    )
    return bool(expected_native) and isinstance(exc, expected_native)


def _admit(key: tuple[str, ...]) -> int | None:
    """``None`` if ``key`` was reported within the interval; otherwise
    how many repeats were held back since its last report."""
    now = _clock()
    with _lock:
        last = _last_sent.get(key)
        if last is not None and now - last[0] < REPORT_INTERVAL_S:
            _last_sent[key] = (last[0], last[1] + 1)
            return None
        _last_sent[key] = (now, 0)
        if len(_last_sent) > _MAX_KEYS:
            oldest = sorted(_last_sent, key=lambda k: _last_sent[k][0])
            for stale in oldest[: len(_last_sent) - _MAX_KEYS]:
                del _last_sent[stale]
        return last[1] if last is not None else 0


def _breadcrumb(message: str, level: str, tags: dict[str, str]) -> None:
    sentry_sdk.add_breadcrumb(
        category='display', message=message, level=level, data=tags
    )


def _send(
    tags: dict[str, str],
    fingerprint: list[str],
    held_back: int,
    detail: dict[str, Any],
) -> sentry_sdk.Scope:
    scope = sentry_sdk.get_current_scope()
    for key, value in tags.items():
        scope.set_tag(key, value)
    scope.set_context(
        'display', {**tags, **detail, 'held_back_since_last': held_back}
    )
    scope.fingerprint = fingerprint
    return scope


def report(
    exc: BaseException,
    *,
    operation: str,
    backend: str | None = None,
    expected: bool | None = None,
) -> None:
    """Report a failed display operation: an event if it is a fault, a
    breadcrumb if it is an expected state (``is_expected`` unless
    ``expected`` says). Never raises."""
    try:
        _report(
            exc,
            operation=operation,
            backend=backend,
            expected=is_expected(exc) if expected is None else expected,
        )
    except Exception:
        logger.debug('Could not report a display failure', exc_info=True)


def report_cec_adapter_failure(
    operation: str, node: str, exc: OSError
) -> None:
    """One CEC adapter's ioctl failed (the others may have answered).

    No physical address and a busy adapter describe the HDMI link, so
    they are breadcrumbs; any other errno, an event. The node is kept
    (``/dev/cec0``): it says which HDMI port.
    """
    report(
        exc,
        operation=f'cec_{operation}:{node}',
        backend='cec',
        expected=isinstance(exc, TimeoutError)
        or getattr(exc, 'errno', None) in _EXPECTED_CEC_ERRNOS,
    )


def _report(
    exc: BaseException,
    *,
    operation: str,
    backend: str | None,
    expected: bool,
) -> None:
    category = error_category(exc)
    if category is not None:
        _stats(display_stats.record, category)
    tags = context(operation, backend=backend, exc=exc)
    name = type(exc).__qualname__
    message = f'{operation}: {name}: {exc}'
    if expected:
        _breadcrumb(message, 'info', tags)
        return
    key = (
        tags['display_backend'],
        operation,
        type(exc).__module__,
        name,
        tags.get('display_command', ''),
    )
    held_back = _admit(key)
    if held_back is None:
        _breadcrumb(f'{message} (repeat, not reported)', 'warning', tags)
        return
    with sentry_sdk.new_scope():
        _send(
            tags,
            ['display-control', tags['display_backend'], operation, name],
            held_back,
            {'error': str(exc)},
        )
        sentry_sdk.capture_exception(exc)


def report_incomplete_snapshot(reason: str) -> None:
    """A Sharp/NEC snapshot that stopped early: the display went quiet
    or broke the link mid-read, or the 45 s budget ran out. Never
    raises."""
    try:
        tags = context('diagnostics', backend='nec')
        where = reason.split(':', 1)[0].strip() or 'unknown'
        held_back = _admit(('nec', 'diagnostics', 'incomplete', where))
        if held_back is None:
            _breadcrumb(f'snapshot incomplete: {reason}', 'warning', tags)
            return
        with sentry_sdk.new_scope():
            _send(
                tags,
                ['display-control', 'nec', 'diagnostics-incomplete', where],
                held_back,
                {'reason': reason},
            )
            sentry_sdk.capture_message(
                f'Sharp/NEC diagnostics snapshot incomplete ({where})',
                level='warning',
            )
    except Exception:
        logger.debug('Could not report an incomplete snapshot', exc_info=True)


def reset() -> None:
    """Forget the selection, identity and rate-limit state (tests)."""
    with _lock:
        _last_sent.clear()
        _selection.clear()
        _identity.clear()
