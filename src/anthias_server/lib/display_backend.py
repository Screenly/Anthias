"""Display-control backends: HDMI-CEC, Sharp/NEC, Samsung or LG, behind
one interface.

Everything that powers the display, switches its input, presses its remote keys or asks about it — the settings
page's on/off buttons, the power schedule, the controller, the v2
System Info ``display_power`` field — goes through the viewer's
``display_power_status`` / ``display_on`` / ``display_off`` commands
(``cec_client``). The viewer answers them with whichever backend is
active here, so callers never know which one it is.

* **CEC** (``lib/cec``): any HDMI sink that implements it.
* **Sharp/NEC** (``lib/necpd``): NEC's external control protocol, over
  the internal UART a Compute Module shares with the display around it,
  or the display's RS-232C / LAN control port. It turns the display on
  and off natively and, unlike CEC, reports health: temperatures, fans,
  self-diagnosis, operating hours, model, serial and firmware.
* **Samsung** (``lib/samsung``): MDC over the display's RS-232C or LAN
  port, for Samsung's commercial displays.
* **LG** (``lib/lg``): LG's RS-232C external control, for LG TVs,
  monitors and signage.

``display_control`` in ``anthias.conf`` picks one:

* ``auto`` (default): Sharp/NEC when a display answers at the
  configured target, or — on a Raspberry Pi Compute Module only — at
  the UART wired to it; then Samsung or LG when a display answers at
  ``samsung_display_target`` / ``lg_display_target`` (only probed when
  set); CEC otherwise. A plain Pi is never probed over its UART, which
  may be driving something else entirely.
* ``cec`` / ``nec`` / ``samsung`` / ``lg``: that backend, whatever
  answers.

The choice is made when the viewer starts, and again when these settings
change or the operator tests the connection in Settings. It is published
to Redis (``BACKEND_KEY``) so the server can label and gate its controls
without asking the viewer.
"""

import logging
from collections.abc import Callable
from typing import Any, Protocol

from anthias_server.lib import cec, display_config, lg, necpd, samsung
from anthias_server.lib.cec import PowerStatus, RemoteKey

logger = logging.getLogger(__name__)

#: Redis key holding the active backend's name, or ``none``.
BACKEND_KEY = 'display_control:backend'

MODES = display_config.MODES


class DisplayBackend(Protocol):
    """What the viewer needs from a way of controlling the display."""

    #: Short name published to Redis and shown to operators.
    name: str

    def errors(self) -> tuple[type[BaseException], ...]:
        """Exceptions its operations raise for a failed attempt."""
        ...

    def busy_errors(self) -> tuple[type[BaseException], ...]:
        """Exceptions meaning "nothing was sent, try again"."""
        ...

    def preempted_errors(self) -> tuple[type[BaseException], ...]:
        """Exceptions meaning a power request cancelled ``diagnostics``.

        Not a failure: the display is fine, so the last report stands.
        """
        ...

    def power_status(self) -> PowerStatus: ...

    def no_answer(self) -> dict[str, str]:
        """Why the last ``power_status()`` was ``NO_PEER``, as
        ``display_errors.failure()``; empty when there is no more to
        say."""
        ...

    def set_power(self, on: bool) -> tuple[int, int]:
        """Returns ``(acknowledged, attempted)``."""
        ...

    def press_key(self, key: RemoteKey) -> tuple[int, int]:
        """Returns ``(acknowledged, attempted)``. Raises
        ``UnsupportedOperationError`` when the backend has no remote
        keys."""
        ...

    def switch_input(self) -> tuple[int, int]:
        """Turn the display on and switch it to this device's input.
        Returns ``(acknowledged, attempted)``. Raises
        ``UnsupportedOperationError`` when the backend cannot."""
        ...

    def diagnostics(self) -> dict[str, Any]: ...


class CecBackend:
    name = 'cec'

    def errors(self) -> tuple[type[BaseException], ...]:
        return cec.CEC_ERRORS

    def busy_errors(self) -> tuple[type[BaseException], ...]:
        return (cec.CecBusyError,)

    def preempted_errors(self) -> tuple[type[BaseException], ...]:
        return ()

    def power_status(self) -> PowerStatus:
        return cec.power_status()

    def no_answer(self) -> dict[str, str]:
        return {}

    def set_power(self, on: bool) -> tuple[int, int]:
        return cec.set_power(on)

    def press_key(self, key: RemoteKey) -> tuple[int, int]:
        return cec.press_key(key)

    def switch_input(self) -> tuple[int, int]:
        return cec.switch_input()

    def diagnostics(self) -> dict[str, Any]:
        # CEC carries no health data; report what the adapters see.
        return {
            'adapters': [
                {
                    'node': a.node,
                    'physical_address': a.physical_address_str,
                    'has_link': a.has_link,
                }
                for a in cec.CecAdapter.enumerate()
            ],
            'power': str(cec.power_status()),
        }


class NecBackend:
    name = 'nec'

    def errors(self) -> tuple[type[BaseException], ...]:
        return necpd.errors()

    def busy_errors(self) -> tuple[type[BaseException], ...]:
        return (necpd.NecBusyError,)

    def preempted_errors(self) -> tuple[type[BaseException], ...]:
        return (necpd.NecPreemptedError,)

    def power_status(self) -> PowerStatus:
        return necpd.power_status()

    def no_answer(self) -> dict[str, str]:
        return {}

    def set_power(self, on: bool) -> tuple[int, int]:
        return necpd.set_power(on)

    def press_key(self, key: RemoteKey) -> tuple[int, int]:
        # Emulated over the volume and mute parameters rather than
        # sent as remote-control (IR) key presses, which an IR lock on
        # the display would swallow without an error.
        if key == RemoteKey.VOLUME_UP:
            return necpd.step_volume(up=True)
        if key == RemoteKey.VOLUME_DOWN:
            return necpd.step_volume(up=False)
        if key == RemoteKey.MUTE:
            return necpd.toggle_mute()
        raise UnsupportedOperationError(
            'channel keys are not available for Sharp/NEC displays'
        )

    def switch_input(self) -> tuple[int, int]:
        raise UnsupportedOperationError(
            'input switching is not available for Sharp/NEC displays yet'
        )

    def diagnostics(self) -> dict[str, Any]:
        return necpd.diagnostics()


class SamsungBackend:
    name = 'samsung'

    def errors(self) -> tuple[type[BaseException], ...]:
        return samsung.errors()

    def busy_errors(self) -> tuple[type[BaseException], ...]:
        return (samsung.SamsungBusyError,)

    def preempted_errors(self) -> tuple[type[BaseException], ...]:
        return ()

    def power_status(self) -> PowerStatus:
        return samsung.power_status()

    def no_answer(self) -> dict[str, str]:
        return samsung.display.no_answer

    def set_power(self, on: bool) -> tuple[int, int]:
        return samsung.set_power(on)

    def press_key(self, key: RemoteKey) -> tuple[int, int]:
        raise UnsupportedOperationError(
            'volume and channel keys are not available for Samsung '
            'displays yet'
        )

    def switch_input(self) -> tuple[int, int]:
        raise UnsupportedOperationError(
            'input switching is not available for Samsung displays yet'
        )

    def diagnostics(self) -> dict[str, Any]:
        return samsung.diagnostics()


class LgBackend:
    name = 'lg'

    def errors(self) -> tuple[type[BaseException], ...]:
        return lg.errors()

    def busy_errors(self) -> tuple[type[BaseException], ...]:
        return (lg.LgBusyError,)

    def preempted_errors(self) -> tuple[type[BaseException], ...]:
        return ()

    def power_status(self) -> PowerStatus:
        return lg.power_status()

    def no_answer(self) -> dict[str, str]:
        return lg.display.no_answer

    def set_power(self, on: bool) -> tuple[int, int]:
        return lg.set_power(on)

    def press_key(self, key: RemoteKey) -> tuple[int, int]:
        raise UnsupportedOperationError(
            'volume and channel keys are not available for LG displays yet'
        )

    def switch_input(self) -> tuple[int, int]:
        raise UnsupportedOperationError(
            'input switching is not available for LG displays yet'
        )

    def diagnostics(self) -> dict[str, Any]:
        return lg.diagnostics()


class DisplayUnavailableError(Exception):
    """Backend selection failed, so this viewer drives no display."""


class UnsupportedOperationError(Exception):
    """The active backend cannot do this (remote keys, input
    switching). Nothing was sent."""


class UnavailableBackend:
    """Installed when selection fails: every operation is refused, so a
    command can't silently fall through to a backend nobody chose."""

    name = 'none'

    def _refuse(self) -> DisplayUnavailableError:
        return DisplayUnavailableError(
            'display control is unavailable: backend selection failed'
        )

    def errors(self) -> tuple[type[BaseException], ...]:
        return (DisplayUnavailableError,)

    def busy_errors(self) -> tuple[type[BaseException], ...]:
        return ()

    def preempted_errors(self) -> tuple[type[BaseException], ...]:
        return ()

    def power_status(self) -> PowerStatus:
        raise self._refuse()

    def no_answer(self) -> dict[str, str]:
        return {}

    def set_power(self, on: bool) -> tuple[int, int]:
        raise self._refuse()

    def press_key(self, key: RemoteKey) -> tuple[int, int]:
        raise self._refuse()

    def switch_input(self) -> tuple[int, int]:
        raise self._refuse()

    def diagnostics(self) -> dict[str, Any]:
        raise self._refuse()


_active: DisplayBackend = CecBackend()


def active() -> DisplayBackend:
    """The backend the viewer uses."""
    return _active


def _mode() -> str:
    from anthias_server.settings import settings

    mode = str(settings['display_control'] or 'auto').strip().lower()
    if mode not in MODES:
        logger.warning('Unknown display_control %r; using auto', mode)
        return 'auto'
    return mode


#: What ``select()`` saw, for ``log_selection()``.
_detection: dict[str, Any] = {}
_mode_used = 'auto'
_configured_target = ''

#: ``auto``: the displays the last ``select()`` tried that did not
#: answer, and why (``display_errors.failure()``).
_unanswered: dict[str, dict[str, str]] = {}


def unanswered() -> dict[str, dict[str, str]]:
    """Backend name to failure, for each display the last ``select()``
    tried without an answer. Empty unless the mode is ``auto``."""
    return dict(_unanswered)


def _answers(
    name: str,
    probe: Callable[[], bool],
    reason: Callable[[], dict[str, str]],
) -> bool:
    if probe():
        return True
    _unanswered[name] = reason()
    return False


def _detect() -> dict[str, Any]:
    """``necpd.detect()``, or ``{}`` (reported) when it fails."""
    from anthias_server.lib import display_telemetry

    try:
        return necpd.detect()
    except Exception as exc:
        logger.warning('Sharp/NEC detection failed', exc_info=True)
        display_telemetry.report(exc, operation='detect', backend='nec')
        return {}


def _nec_found(configured: str, found: dict[str, Any]) -> bool:
    """``auto``: whether to use Sharp/NEC on this device."""
    if not configured:
        for warning in found.get('warnings') or []:
            logger.warning('Sharp/NEC: %s', warning)
        # Only a Compute Module sits inside a Sharp/NEC display; on any
        # other board the UART is not ours to write to.
        if not found.get('compute_module') or not found.get('serial_port'):
            return False
    return _answers('nec', necpd.probe, lambda: necpd.probe_error)


def select() -> DisplayBackend:
    """Choose the backend for this device. Called by the viewer, one
    call at a time."""
    global _active, _detection, _mode_used, _configured_target
    from anthias_server.settings import settings

    mode = _mode()
    configured = str(settings['nec_display_target'] or '').strip()
    found = _detect()
    _unanswered.clear()
    _detection, _mode_used, _configured_target = found, mode, configured
    if mode == 'nec' or (mode == 'auto' and _nec_found(configured, found)):
        _active = NecBackend()
    elif mode == 'samsung' or (
        mode == 'auto'
        and samsung.target()
        and _answers(
            'samsung', samsung.probe, lambda: samsung.display.probe_error
        )
    ):
        _active = SamsungBackend()
    elif mode == 'lg' or (
        mode == 'auto'
        and lg.target()
        and _answers('lg', lg.probe, lambda: lg.display.probe_error)
    ):
        _active = LgBackend()
    else:
        _active = CecBackend()
    logger.info('Display control: %s (display_control=%s)', _active.name, mode)
    return _active


def _detection_outcome(published: str) -> str:
    """How detection went, as one low-cardinality word for telemetry."""
    if not _detection:
        return 'failed'
    if _mode_used != 'auto':
        return 'forced'
    if published == 'nec':
        return 'nec_found'
    if published in ('samsung', 'lg'):
        return f'{published}_found'
    if not _configured_target:
        if not _detection.get('compute_module'):
            return 'not_cm'
        if not _detection.get('serial_port'):
            return 'no_uart'
    return 'nec_absent'


def _vendor_target(published: str) -> str:
    """The redacted Samsung/LG target, when one of them was picked."""
    from anthias_server.lib import display_telemetry

    if published == 'samsung':
        return display_telemetry.redact_target(
            samsung.target(), default_port='1515'
        )
    if published == 'lg':
        return display_telemetry.redact_target(lg.target())
    return ''


def log_selection(published: str, cec_adapters: int) -> dict[str, Any]:
    """Log one line summarizing the backend choice, for field triage.

    Support can read it from a user's viewer logs (``Display control
    selected: backend=nec mode=auto compute_module=CM4 ...``); the same
    summary tags every later Sentry event from the viewer
    (``display_telemetry.record_selection``). Returns the summary.
    """
    from anthias_server.lib import display_telemetry

    detection = _detection
    target = _configured_target or str(detection.get('serial_port') or '')
    summary: dict[str, Any] = {
        'backend': published,
        'mode': _mode_used,
        'detection': _detection_outcome(published),
        'board': detection.get('model') or 'unknown',
        'compute_module': detection.get('compute_module') or '',
        'uart': detection.get('serial_port') or '',
        'uart_method': detection.get('method') or '',
        'nec_target': display_telemetry.redact_target(target),
        'nec_target_source': 'configured'
        if _configured_target
        else 'detected',
        'nec_monitor_id': necpd.monitor_id() if published == 'nec' else '',
        'vendor_target': _vendor_target(published),
        'cec_adapters': cec_adapters,
        'necpd_version': display_telemetry.necpd_version(),
        'warnings': list(detection.get('warnings') or []),
    }
    logger.info(
        'Display control selected: %s',
        ' '.join(f'{key}={value!r}' for key, value in summary.items()),
        extra={'display_selection': summary},
    )
    display_telemetry.record_selection(summary)
    return summary


def set_unavailable() -> None:
    """Refuse display commands from now on (selection failed)."""
    global _active
    _active = UnavailableBackend()


def publish(name: str) -> None:
    """Record the active backend (``cec``, ``nec``, ``samsung``, ``lg``
    or ``none``)."""
    from anthias_common.utils import connect_to_redis

    connect_to_redis().set(BACKEND_KEY, name)


def withdraw() -> None:
    """Forget the published backend until the viewer picks one again."""
    from anthias_common.utils import connect_to_redis

    connect_to_redis().delete(BACKEND_KEY)
