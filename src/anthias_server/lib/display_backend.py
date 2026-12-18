"""Display-control backends: HDMI-CEC or Sharp/NEC, behind one interface.

Everything that powers the display or asks about it — the settings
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

``display_control`` in ``anthias.conf`` picks one:

* ``auto`` (default): Sharp/NEC when a display answers at the
  configured target, or — on a Raspberry Pi Compute Module only — at
  the UART wired to it; CEC otherwise. A plain Pi is never probed over
  its UART, which may be driving something else entirely.
* ``cec`` / ``nec``: that backend, whatever answers.

The choice is made once, when the viewer starts, and published to
Redis (``BACKEND_KEY``) so the server can label and gate its controls
without asking the viewer.
"""

import logging
from typing import Any, Protocol

from anthias_server.lib import cec, necpd
from anthias_server.lib.cec import PowerStatus

logger = logging.getLogger(__name__)

#: Redis key holding the active backend's name, or ``none``.
BACKEND_KEY = 'display_control:backend'

MODES = ('auto', 'cec', 'nec')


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

    def set_power(self, on: bool) -> tuple[int, int]:
        """Returns ``(acknowledged, attempted)``."""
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

    def set_power(self, on: bool) -> tuple[int, int]:
        return cec.set_power(on)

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

    def set_power(self, on: bool) -> tuple[int, int]:
        return necpd.set_power(on)

    def diagnostics(self) -> dict[str, Any]:
        return necpd.diagnostics()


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


def _nec_found() -> bool:
    """``auto``: whether to use Sharp/NEC on this device."""
    from anthias_server.settings import settings

    configured = str(settings['nec_display_target'] or '').strip()
    if not configured:
        try:
            found = necpd.detect()
        except Exception:
            logger.warning('Sharp/NEC detection failed', exc_info=True)
            return False
        for warning in found.get('warnings') or []:
            logger.warning('Sharp/NEC: %s', warning)
        # Only a Compute Module sits inside a Sharp/NEC display; on any
        # other board the UART is not ours to write to.
        if not found.get('compute_module') or not found.get('serial_port'):
            return False
    return necpd.probe()


def select() -> DisplayBackend:
    """Choose the backend for this device. Called once by the viewer."""
    global _active
    mode = _mode()
    if mode == 'nec' or (mode == 'auto' and _nec_found()):
        _active = NecBackend()
    else:
        _active = CecBackend()
    logger.info('Display control: %s (display_control=%s)', _active.name, mode)
    return _active


def publish(name: str) -> None:
    """Record the active backend (``cec``, ``nec`` or ``none``)."""
    from anthias_common.utils import connect_to_redis

    connect_to_redis().set(BACKEND_KEY, name)


def withdraw() -> None:
    """Forget the published backend until the viewer picks one again."""
    from anthias_common.utils import connect_to_redis

    connect_to_redis().delete(BACKEND_KEY)
