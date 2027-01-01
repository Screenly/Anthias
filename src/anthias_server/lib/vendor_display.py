"""What the Samsung and LG display backends share.

Both drive one display over its control port, through a protocol that
lives in Rust (``anthias_native.samsung`` from ``Screenly-Labs/samsung-rs``,
``anthias_native.lg`` from ``Screenly-Labs/lg-rs``). This module is the
Anthias side of either: which display to talk to, the lock that keeps
two commands off the wire at once, and the translation into the
``PowerStatus`` vocabulary the other backends use. Like CEC and
Sharp/NEC, it runs in the viewer, the container that can open the
serial port (see ``cec_client``).

Unlike Sharp/NEC there is no detection: a Compute Module is never
wired to these displays, and a USB serial adapter could be driving
anything, so a display is only ever talked to at a target the operator
configured.
"""

import importlib
import json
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
#: milliseconds over RS-232C; LAN links get the same budget.
TIMEOUT_MS = 2000

_LOCK_WAIT_S = 5


class DisplayBusyError(Exception):
    """Another command was on the wire; nothing was sent."""


class DisplayNotConfiguredError(Exception):
    """No display target is configured."""


class DisplayConfigurationError(Exception):
    """The configured target or display ID is invalid."""


class VendorDisplay:
    """One vendor's backend, configured from ``anthias.conf``.

    ``target_key`` names the setting holding the serial device or LAN
    address, ``id_key`` the one holding the display's address on a
    daisy chain, which goes to the native calls as ``id_kwarg``.
    """

    def __init__(
        self,
        *,
        name: str,
        label: str,
        native_module: str,
        target_key: str,
        id_key: str,
        id_kwarg: str,
        id_range: range,
        default_id: int,
        max_operation_s: float,
        busy: type[DisplayBusyError],
        not_configured: type[DisplayNotConfiguredError],
        configuration: type[DisplayConfigurationError],
    ) -> None:
        self.name = name
        self.label = label
        self.native_module = f'anthias_native.{native_module}'
        self.target_key = target_key
        self.id_key = id_key
        self.id_kwarg = id_kwarg
        self.id_range = id_range
        self.default_id = default_id
        self.max_operation_s = max_operation_s
        self.busy = busy
        self.not_configured = not_configured
        self.configuration = configuration
        self._lock = threading.Lock()
        #: Why the last ``probe()`` got no answer, and why the last
        #: ``power_status()`` was ``NO_PEER``: ``display_errors.failure()``.
        self.probe_error: dict[str, str] = {}
        self.no_answer: dict[str, str] = {}

    def native(self) -> ModuleType:
        # Imported lazily so the server, which imports the backends for
        # their constants, loads without the extension.
        importlib.import_module('anthias_native')
        return importlib.import_module(self.native_module)

    def errors(self) -> tuple[type[BaseException], ...]:
        """Exceptions a display operation can raise.

        Built without importing the extension, as ``necpd.errors()`` is,
        so an extension that fails to load surfaces as an ordinary,
        handled ``ImportError`` (or loader ``OSError``).
        """
        base: tuple[type[BaseException], ...] = (
            OSError,
            ImportError,
            self.busy,
            self.not_configured,
            self.configuration,
        )
        return (*base, *self._native_errors('Error'))

    def _native_errors(self, suffix: str) -> tuple[type[BaseException], ...]:
        """The loaded binding's ``<Vendor><suffix>`` exception, or
        nothing when the extension is not loaded."""
        prefix = self.native_module.rsplit('.', 1)[-1].capitalize()
        found = getattr(
            sys.modules.get(self.native_module), f'{prefix}{suffix}', None
        )
        if isinstance(found, type) and issubclass(found, BaseException):
            return (found,)
        return ()

    def _settings(self) -> Any:
        from anthias_server.settings import settings

        return settings

    def target(self) -> str | None:
        """The configured target, or ``None``."""
        configured = str(self._settings()[self.target_key] or '').strip()
        return configured or None

    def display_id(self) -> int:
        """The configured display address, checked against the range
        the protocol can carry."""
        raw = str(self._settings()[self.id_key] or '').strip()
        if not raw:
            return self.default_id
        try:
            value = int(raw, 10)
        except ValueError:
            value = -1
        if value not in self.id_range:
            raise self.configuration(
                f'{self.id_key} must be {self.id_range.start}-'
                f'{self.id_range.stop - 1}, not {raw!r}'
            )
        return value

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        if not self._lock.acquire(timeout=_LOCK_WAIT_S):
            raise self.busy('another display command is in progress')
        try:
            yield
        finally:
            self._lock.release()

    def _run[T](self, fn: Callable[[ModuleType, str, dict[str, Any]], T]) -> T:
        where = self.target()
        if not where:
            raise self.not_configured(
                f'no {self.label} display target ({self.target_key})'
            )
        kwargs: dict[str, Any] = {
            self.id_kwarg: self.display_id(),
            'timeout_ms': TIMEOUT_MS,
        }
        native = self.native()
        with self._exclusive():
            try:
                return fn(native, where, kwargs)
            except ValueError as exc:
                raise self.configuration(
                    f'invalid {self.label} configuration: {exc}'
                ) from exc

    def probe(self) -> bool:
        """Whether a display answers at the configured target.

        Asks for the power state. Used once at viewer start to pick the
        backend, so it must not raise.
        """
        self.probe_error = {}
        try:
            status = self._query_power('probe')
        except Exception as exc:
            from anthias_server.lib import display_errors, display_telemetry

            logger.info(
                'No %s display answered: %s',
                self.label,
                display_errors.redact(exc),
            )
            display_telemetry.report(exc, operation='probe', backend=self.name)
            self.probe_error = display_errors.failure(self.name, exc)
            return False
        if status is PowerStatus.NO_PEER:
            self.probe_error = self.no_answer
            return False
        return True

    def power_status(self) -> PowerStatus:
        """The display's power state, ``NO_PEER`` when it did not
        answer in time."""
        return self._query_power('power_status')

    def _query_power(self, operation: str) -> PowerStatus:
        self.no_answer = {}
        try:
            raw = self._run(
                lambda native, where, kw: native.display_power_status(
                    where, **kw
                )
            )
        except Exception as exc:
            if not isinstance(exc, self._native_errors('TimeoutError')):
                raise
            from anthias_server.lib import display_errors, display_telemetry

            logger.info('No %s display answered: %s', self.label, exc)
            display_telemetry.report(
                exc, operation=operation, backend=self.name
            )
            self.no_answer = display_errors.failure(self.name, exc)
            return PowerStatus.NO_PEER
        return PowerStatus(raw)

    def set_power(self, on: bool) -> tuple[int, int]:
        """Turn the display on or off (standby). Returns
        ``(acknowledged, attempted)`` like ``cec.set_power``."""
        acknowledged, attempted = self._run(
            lambda native, where, kw: native.display_set_power(where, on, **kw)
        )
        return int(acknowledged), int(attempted)

    def diagnostics(self) -> dict[str, Any]:
        """What the display reports about itself (identity, power and
        whatever health the protocol carries). A field the display
        refuses is listed under ``errors`` rather than failing it."""
        raw = self._run(
            lambda native, where, kw: native.diagnostics(where, **kw)
        )
        if isinstance(raw, str):
            raw = json.loads(raw)
        return dict(raw)

    def main(self, argv: list[str] | None = None) -> int:
        """``status|on|off|diagnostics``, for checking a display by hand
        inside the viewer container with the viewer's settings."""
        args = sys.argv[1:] if argv is None else argv
        command = args[0] if args else 'diagnostics'
        result: Any
        if command == 'status':
            result = str(self.power_status())
        elif command in ('on', 'off'):
            result = self.set_power(command == 'on')
        elif command == 'diagnostics':
            result = self.diagnostics()
        else:
            print(
                f'usage: python -m anthias_server.lib.{self.name} '
                'status|on|off|diagnostics',
                file=sys.stderr,
            )
            return 2
        print(json.dumps(result, indent=2, default=str))
        return 0
